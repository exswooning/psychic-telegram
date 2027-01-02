"""Complete thread reads and duplicate-safe target-only comment/reply delivery."""

from __future__ import annotations

import hashlib
import html
import failpoints
import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from account_in_use import keeps
from link_rewrite import rewrite_text
from db import utc_now
from pagination import every_permission
from verification_reads import status_of

log = logging.getLogger(__name__)
FIELDS = ("id,content,anchor,quotedFileContent,createdTime,resolved,author(displayName,me),"
          "replies(id,content,createdTime,action,author(displayName,me))")


# What a file of each type starts with. A type not listed is never judged.
SIGNATURES = {
    "application/vnd.openxmlformats-officedocument.": (b"PK",),
    "application/zip": (b"PK",),
    "application/msword": (b"\xd0\xcf\x11\xe0",),
    "application/vnd.ms-excel": (b"\xd0\xcf\x11\xe0",),
    "application/vnd.ms-powerpoint": (b"\xd0\xcf\x11\xe0",),
    "application/pdf": (b"%PDF",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG",),
    "image/gif": (b"GIF8",),
}
UNREADABLE_BY_GOOGLE = "SKIPPED_COMMENTS_UNREADABLE"
HELD = "COMMENTS_HELD"      # new comments on a copy somebody outside can open
UNSURE_SEC = 600      # a write whose answer never came can still land for a moment: what is not there after this never was


def not_its_type(svc, fid, execute=lambda fn: fn()) -> bool:
    """True only when the file's own bytes are not the type it claims. Google answers HTTP 500 for such a file's
    comments every time, on either tenant (a. -> b., 6 Dec 2026: four 19,795,615-byte "BITPORT-" placeholders named
    .docx, .doc and .jpg; operator: name them, do not block). False for a type with no known signature or bytes that
    could not be read: never a guess."""
    try:
        mime = execute(lambda: svc.files().get(fileId=fid, fields="mimeType", supportsAllDrives=True).execute())["mimeType"]
        want = next((m for prefix, m in SIGNATURES.items() if mime.startswith(prefix)), None)
        if not want:
            return False
        req = svc.files().get_media(fileId=fid)
        req.headers["Range"] = "bytes=0-7"
        head = execute(req.execute)
        return bool(head) and not any(head.startswith(m) for m in want)
    except Exception:      # noqa: BLE001 - could not judge: let the original failure stand
        return False


def list_threads(svc, fid, execute=lambda fn: fn()):
    out, token, seen = [], None, set()
    while True:
        response = execute(
            lambda: (
                svc.comments()
                .list(
                    fileId=fid,
                    pageSize=100,
                    pageToken=token,
                    fields="nextPageToken,comments(" + FIELDS + ")",
                )
                .execute()
            )
        )
        out.extend(response.get("comments", []))
        token = response.get("nextPageToken")
        if not token:
            return out
        if token in seen:
            raise RuntimeError("Comment inventory repeated a page token")
        seen.add(token)


# "+name@x" (or "@name@x") in a comment mentions that person, and writing it can make Google email
# them -- from dharan.gov.np, a new message in a SOURCE mailbox. A copy names them as plain text and
# mails nobody (operator, 16 Nov 2026: the source must not change at all). "a+b@x" is an address.
_MENTION = re.compile(r"(?<![\w.+-])[+@](?=[\w.%+'-]+@[\w-]+(?:\.[\w-]+)+)")


def _unmention(text):
    return _MENTION.sub("", text)


def _text(value):
    # Drive keeps a comment's text without the trailing space the engine writes after the
    # "[Author, date]" prefix, so an exact comparison called every action-only reply
    # (empty body) "differs" and refused it. Trailing whitespace is not a difference.
    # Only text is trimmed: quotedFileContent is an object ({"mimeType", "value"}), and trimming it
    # failed health@, ward15@ and ward4@ with "'dict' object has no attribute 'rstrip'" (7 Nov 2026).
    # Nor is a mention's "+": a copy made before 16 Nov kept it and is the same comment.
    if isinstance(value, str):
        return _unmention(value).rstrip()
    return "" if value is None else value


def _quote(q):
    """A quote as (mimeType, value); an empty one and none at all are the same (Drive drops an empty quote)."""
    value = q.get("value") if isinstance(q, dict) else None
    return (q.get("mimeType"), value) if value else None


def quote_match(source, target) -> str:
    """'same', 'escaped' or 'differs'. Drive HTML-escapes a quote when a comment is written, and the engine
    used to post the value as read (already escaped), so every copy made before 15 Nov 2026 carries one more
    level ('&amp;' -> '&amp;amp;'; health@, ward4@ on account 3). 'escaped' names exactly that and nothing else."""
    a, b = _quote(source), _quote(target)
    if a == b:
        return "same"
    if a and b and a[0] == b[0] and html.escape(a[1], quote=False) == b[1]:
        return "escaped"
    return "differs"


def for_writing(quoted):
    """The quote as it must be sent so Drive stores what the source shows: one level un-escaped."""
    return {**quoted, "value": html.unescape(quoted["value"])} if _quote(quoted) else quoted


def _body_matches(found, body):
    # Only comment text has Drive's trailing-whitespace normalization. A quote matches exactly or with the one
    # extra escaping level of an older copy of ours; any other change is a target edit and is preserved.
    def same(key, value):
        if key == "content":
            return _text(found.get(key)) == _text(value)
        if key == "quotedFileContent":
            return quote_match(value, found.get(key)) != "differs"
        return found.get(key) == value
    return all(same(key, value) for key, value in body.items())


def content(row, lookup):
    author = (row.get("author") or {}).get("displayName") or "unknown"
    return (
        "["
        + author
        + ", "
        + (row.get("createdTime") or "")[:10]
        + "] "
        + _unmention(rewrite_text(row.get("content", ""), lookup)[0])
    )


def authored(row, lookup):
    """A comment posted as its own author: their words alone. Its date cannot be carried (createdTime is read-only
    everywhere, the Docs UI included) and the operator chose no note for it (21 Nov 2026)."""
    return _unmention(rewrite_text(row.get("content", ""), lookup)[0])


def _forms(row, lookup):
    """Every text a faithful copy of this comment may carry: posted as its author, by the owner with the author
    named (when the author has no account or no access), or as an old copy wrote it."""
    return (_text(authored(row, lookup)), _text(content(row, lookup)), _text(rewrite_text(row.get("content", ""), lookup)[0]))


def differences(source, target, lookup):
    remaining = list(target)
    diffs = []
    for comment in source:
        candidates = [
            c
            for c in remaining
            if _text(c.get("content")) in _forms(comment, lookup)
        ]
        if len(candidates) > 1:
            # Two threads with the same words on different spots (live, finance@s.: one PDF,
            # "[FINANCE, 2023-01-13]" twice): the anchor tells them apart, as delivery does.
            candidates = [c for c in candidates if c.get("anchor") == comment.get("anchor")
                          and quote_match(comment.get("quotedFileContent"), c.get("quotedFileContent")) != "differs"]
        if len(candidates) != 1:
            diffs.append("comment thread missing or ambiguous")
            continue
        found = candidates[0]
        remaining.remove(found)
        if bool(comment.get("resolved")) != bool(found.get("resolved")):
            diffs.append("comment resolution differs")
        if comment.get("anchor") != found.get("anchor"):
            diffs.append("comment anchor differs")
        quoted = quote_match(comment.get("quotedFileContent"), found.get("quotedFileContent"))
        if quoted == "escaped":
            diffs.append("comment quote escaped twice (Drive escapes on write; copy made before the fix)")
        elif quoted == "differs":
            diffs.append("comment quotedFileContent differs")
        actual = [(_text(r.get("content")), r.get("action", "")) for r in found.get("replies", [])]
        pending = list(actual)
        for r in comment.get("replies", []):
            forms = {(f, r.get("action", "")) for f in _forms(r, lookup)}
            hit = next((a for a in pending if a in forms), None)
            if hit is None:
                diffs.append("comment replies differ")
                break
            pending.remove(hit)
        else:
            if pending:
                diffs.append("comment replies differ")
    if remaining:
        diffs.append("extra target comment threads")
    return diffs


def outsider_can_open(db, svc, call, tid, home) -> bool:
    """A named person or group outside the new Workspace (`home`) can open this copy. Google decides whom it emails about
    a comment and publishes no rule for one written by a program, and nobody outside is ever to be notified."""
    ours = {(r["target_email"] or "").lower() for r in db.all_identities()}
    rows = every_permission(lambda t: call(lambda: svc.permissions().list(
        fileId=tid, supportsAllDrives=True, pageToken=t, fields="nextPageToken,permissions(type,emailAddress,view)").execute(),
        write=False))
    named = {(p.get("emailAddress") or "").lower() for p in rows if p.get("type") in ("user", "group")} - ours - {""}
    return any(not who.endswith("@" + (home or "").lower()) for who in named)


def _digest(text) -> str:
    return hashlib.sha1(str(_text(text)).encode()).hexdigest()[:16]


def reconcile(migrator, sid, tid, standing=False):
    """Every comment and reply of the old file on its copy, each once. Returns how many writes that took.

    `standing`: a catch-up, on a copy people can already open. Where somebody outside can, new comments are held and
    named instead (HELD). What somebody in the new Workspace deleted or rewrote stays theirs, and no longer keeps the
    file's other comments back: it is reported once those are written."""
    from domain_guard import require_not_source

    require_not_source(
        migrator.target_user.rsplit("@", 1)[-1], migrator.settings.source_domain
    )
    if migrator.db.get_target_id(migrator.source_user, sid, "file") != tid:
        raise RuntimeError("Comment repair requires an exact mapped target file")
    lookup = migrator.db.target_for_source_id
    source = list_threads(
        migrator.src, sid, lambda fn: migrator._retry(fn, write=False, tenant="source")
    )
    target = list_threads(
        migrator.tgt, tid, lambda fn: migrator._retry(fn, write=False)
    )
    written, held, problems, outside = 0, 0, [], None
    long_ago = (datetime.now(timezone.utc) - timedelta(seconds=UNSURE_SEC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with migrator.db.write() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS comment_delivery_attempts (
            source_user TEXT,item_key TEXT,target_file TEXT,state TEXT,updated_at TEXT,wrote TEXT,
            PRIMARY KEY(source_user,item_key))""")
        if "wrote" not in {r[1] for r in c.execute("PRAGMA table_info(comment_delivery_attempts)")}:
            c.execute("ALTER TABLE comment_delivery_attempts ADD COLUMN wrote TEXT")

    def attempt(key, state, wrote=None):
        with migrator.db.write() as c:
            c.execute("INSERT OR REPLACE INTO comment_delivery_attempts (source_user,item_key,target_file,state,updated_at,"
                      "wrote) VALUES(?,?,?,?,?,?)", (migrator.source_user, key, tid, state, utc_now(), wrote))

    def theirs(text):
        """Deleted or rewritten in the new Workspace. In an account in use that is the person's own business."""
        if not (standing and keeps(migrator.settings)):
            problems.append(text)

    def hold(n=1) -> bool:
        nonlocal held, outside
        if standing and outside is None:
            outside = outsider_can_open(migrator.db, migrator.tgt, migrator._retry, tid, migrator.settings.target_domain)
        held += n if outside else 0
        return bool(outside)

    def first_way(options, send):
        """(body, answer) of the best way Google allows, or (None, None) once it has refused them all: that is named at the
        end, and the file's other comments go on. Only a plain no moves to the next way and only "slow down" is asked
        again, for neither wrote anything. After any other error it may be there, and a copy is never made twice."""
        def once():
            try:
                return send(body, svc()), None
            except Exception as exc:      # noqa: BLE001 - told apart below
                if status_of(exc) == 429:
                    raise
                return None, exc
        try:
            for body, svc in options:
                done, no = migrator._retry(once)
                if no is None:
                    return body, done
                if not _refused(no):
                    raise no
        except Exception as exc:
            exc.written = written      # the file's time moved with what was written before
            raise
        problems.append(str(no))
        return None, None

    def deliver(key, kind, row, options, candidates, create, update):
        """The copy's id of this comment or reply, written now if it is new; None when it is not there."""
        nonlocal written
        # Keyed by file: a comment id is unique within one file only -- live, ss@'s two
        # copies of one Doc both carried AAABghWPKe8, the second found the first's mapping
        # and stopped ("Mapped comment/reply is missing"). An old unscoped mapping counts
        # only when its comment is on THIS file's copy.
        legacy = migrator.db.get_target_id(migrator.source_user, key, kind)
        key = f"{sid}::{key}"
        mapped = migrator.db.get_target_id(migrator.source_user, key, kind)
        if not mapped and legacy and any(r["id"] == legacy for r in candidates):
            mapped = legacy
        # Only an attempt against THIS target file says anything about it. A file re-copied to a new
        # target (repair, quarantine) clears its comments' mappings but not their attempt rows, and the
        # old copy's rows then blocked the new copy's comments for good (finance@, it.department@:
        # "needs reconciliation", live 7 Nov 2026) -- the user's comments never reached the new file.
        prior = migrator.db.conn.execute(
            "SELECT target_file, wrote, state, updated_at FROM comment_delivery_attempts WHERE source_user=? AND item_key=?",
            (migrator.source_user, key)).fetchone()
        if mapped:
            found = next((r for r in candidates if r["id"] == mapped), None)
            if found:
                if any(_body_matches(found, b) for b, _ in options):
                    return mapped
                shown = ((prior["wrote"] if prior else None) or "").partition(":")[2]
                if shown != _digest(found.get("content")) or any(_text(b["content"]) == _text(found.get("content")) for b, _ in options):
                    theirs("Existing target comment/reply differs; preserve possible target edits")
                elif not hold():      # as Bitport wrote it: rewritten on the old side since, or a file it links to came (lesson 319)
                    body, _ = first_way(options, lambda b, svc: update(svc, mapped, b["content"]).execute())
                    if body:
                        written += 1
                        attempt(key, "CONFIRMED", f"{_digest(row.get('content'))}:{_digest(body['content'])}")
                return mapped
            # A proven receipt for another target copy is not evidence
            # about this freshly mapped file. Missing replies on the SAME
            # copy, or without that receipt, remain a target-edit hold.
            if not prior or not str(prior["target_file"] or "").strip() or prior["target_file"] == tid:
                theirs("Mapped comment/reply is missing; do not create another blindly")
                return None
        matches = [
            r for r in candidates if any(_body_matches(r, b) for b, _ in options)
        ]
        if len(matches) > 1:
            problems.append("Ambiguous comment/reply copies")
            return None
        if matches:
            target_id, text = matches[0]["id"], matches[0].get("content")
        else:
            # Written once and not there any more, or written just now without an answer: never a second one blindly.
            if prior and prior["target_file"] == tid and prior["state"] != "REFUSED" and not (
                    prior["state"] == "UNCERTAIN" and prior["updated_at"] < long_ago):
                problems.append("Prior uncertain comment/reply delivery needs reconciliation")
                return None
            if hold(1 + len(row.get("replies") or [])):
                return None
            attempt(key, "UNCERTAIN")
            try:
                body, created = first_way(options, lambda b, svc: failpoints.hit(
                    "drive.comment.created", create(svc, b).execute(), user=migrator.source_user))
            except Exception as exc:
                if status_of(exc) == 429:
                    attempt(key, "REFUSED")
                raise
            if not body:
                attempt(key, "REFUSED")      # by everybody, so nothing was written: the next run may
                return None
            target_id, text = created["id"], body["content"]
            written += 1
        migrator.db.record_mapping(migrator.source_user, key, target_id, kind)
        attempt(key, "CONFIRMED", f"{_digest(row.get('content'))}:{_digest(text)}")
        return target_id

    writers = _Writers(migrator, sid)

    def ways(row, extra):
        """(body, service) for each way to post this row: as its author's target account, then by the owner with
        the author named in the text."""
        out = []
        who = writers.account(row)
        if who:
            out.append(({"content": authored(row, lookup), **extra}, lambda w=who: writers.client(w)))
        out.append(({"content": content(row, lookup), **extra}, lambda: migrator.tgt))
        return out

    for comment in source:
        extra = {f: comment[f] for f in ("anchor", "quotedFileContent") if comment.get(f)}
        cid = deliver(
            comment["id"],
            "comment",
            comment,
            ways(comment, extra),
            target,
            lambda svc, b: svc.comments().create(
                fileId=tid, fields=FIELDS,
                body={**b, **({"quotedFileContent": for_writing(b["quotedFileContent"])}
                              if "quotedFileContent" in b else {})}),
            lambda svc, mapped, text: svc.comments().update(fileId=tid, commentId=mapped, body={"content": text}, fields="id"),
        )
        if not cid:
            continue
        found = next((c for c in target if c["id"] == cid), {})
        for reply in comment.get("replies", []):
            deliver(
                comment["id"] + "::" + reply["id"],
                "comment_reply",
                reply,
                ways(reply, {"action": reply["action"]} if reply.get("action") else {}),
                found.get("replies", []),
                lambda svc, b, c=cid: svc.replies().create(
                    fileId=tid, commentId=c, body=b, fields="id,content,action"),
                lambda svc, mapped, text, c=cid: svc.replies().update(
                    fileId=tid, commentId=c, replyId=mapped, body={"content": text}, fields="id"),
            )
    if problems:
        exc = RuntimeError(problems[0])
        exc.written = written
        raise exc
    row = migrator.db.get_audit(migrator.source_user, sid, "comment")
    if held:
        name = migrator.db.conn.execute("SELECT source_name FROM id_mapping WHERE source_user=? AND source_id=? AND type='file'",
                                        (migrator.source_user, sid)).fetchone()
        migrator.db.log_audit(migrator.source_user, sid, "comment", HELD,
                              f"file: {(name and name[0]) or sid}\n{held} new comment{'' if held == 1 else 's'} not migrated: "
                              "somebody outside the new Workspace can open this file, and Google might email them about it. A "
                              "check on the One-to-one page with its repair box ticked migrates them")
    # A thread an earlier pass left FAILED (a lost reply, a dropped connection) is whole now: say so, so the fix is
    # on record (item_retries) -- t08's comment was reconciled and CONFIRMED while its row still read FAILED
    # (fp2-live run.reply_lost, 24 Nov 2026).
    elif row and row["status"] in ("FAILED", HELD):
        migrator.db.log_audit(migrator.source_user, sid, "comment", "SUCCESS",
                              "comment thread reconciled on a later pass")
    return written


def _refused(exc) -> bool:
    """Google said no and wrote nothing: no access to the file (403/404), an account without a licence (401), no such account
    to act as, or not like this (400)."""
    return status_of(exc) in (400, 401, 403, 404) or type(exc).__name__ == "RefreshError"


_NAMES: dict = {}
_NAMES_LOCK = threading.Lock()


def _everybody(migrator, domain: str):
    """(address, full name) of the old Workspace's people. Without an administrator there: as somebody who signed in sees its
    directory, or, where it keeps that from apps, of those who signed in, each by the name their own Drive gives them."""
    if getattr(migrator.settings, "source_auth", "admin") == "user":
        import oauth_store
        import user_signin
        if known := user_signin.colleagues(migrator.settings, migrator.auth):
            yield from known.items()
            return
        for who in oauth_store.signed_in(migrator.settings.user_token_dir):
            try:
                yield who, migrator.auth.source_drive(who).about().get(fields="user(displayName)").execute(
                    num_retries=3)["user"].get("displayName")
            except Exception as exc:      # noqa: BLE001 - one person's sign-in ended: the others' comments keep their authors
                log.warning("the name of %s could not be read: %s", who, str(exc)[:200])
        return
    svc, token = migrator.auth.source_directory(), None
    while True:
        r = migrator._retry(lambda t=token: svc.users().list(
            domain=domain, maxResults=500, pageToken=t,
            fields="nextPageToken,users(primaryEmail,name(fullName))").execute(), write=False, tenant="source")
        yield from ((u["primaryEmail"], (u.get("name") or {}).get("fullName")) for u in r.get("users", []))
        token = r.get("nextPageToken")
        if not token:
            return


def _source_names(migrator) -> dict:
    """Full name -> source addresses, once per process. A comment names its author only by display name: Drive returns
    no address, no permission id (requested, never sent), and a photo link that differs from the sharing list's
    (measured on b., 21 Nov 2026). A listing that fails is not kept."""
    domain = (getattr(migrator.settings, "source_domain", "") or "").lower()
    with _NAMES_LOCK:
        if domain in _NAMES:
            return _NAMES[domain]
        names: dict = {}
        try:
            for address, full in _everybody(migrator, domain):
                if full and full.strip():
                    names.setdefault(full.strip().lower(), []).append(address.lower())
        except Exception:      # noqa: BLE001 - unknown authors are posted by the owner, named in the text
            return {}
        _NAMES[domain] = names
        return names


class _Writers:
    """Who wrote each source comment, as a target account Bitport can act as (domain-wide delegation: no password).
    Matched by full name among the source's people, and only when exactly one person has it: two people of one name,
    an outsider or a deleted account are posted by the owner, naming the author -- never guessed."""

    def __init__(self, migrator, sid):
        self.m, self.sid, self._clients = migrator, sid, {}

    def account(self, row):
        if not getattr(self.m.settings, "comments_as_author", True):
            return None
        author = row.get("author") or {}
        if author.get("me"):
            return self.m.target_user
        emails = _source_names(self.m).get((author.get("displayName") or "").strip().lower(), [])
        return self.m.db.resolve_identity(emails[0]) if len(emails) == 1 else None

    def client(self, account):
        if account == self.m.target_user:
            return self.m.tgt
        if account not in self._clients:
            self._clients[account] = self.m.auth.target_drive(account)
        return self._clients[account]
