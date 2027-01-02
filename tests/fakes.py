"""
tests/fakes.py
==============
In-memory doubles for the Drive, Gmail and Calendar APIs.

Why fakes rather than mocks
---------------------------
A `Mock()` records that `files().create()` was called. It cannot tell you that
your recursive mirror created the *same folder twice on resume*, or that your
delta pass re-uploaded a file whose `modifiedTime` did not change. Those are the
bugs that actually hurt in a migration, and they only surface against something
that holds state.

So these fakes are small working implementations: a dict of files with parent
pointers, a permission store, a message store. The engine under test cannot tell
the difference at the call surface, and assertions can be made about the
resulting *state* ("the target has exactly 14 files") rather than about call
counts.

They mirror `googleapiclient`'s chained builder style exactly::

    drive.files().list(q=...).execute()
    calendar.events().import_(calendarId=..., body=...).execute()

Fault injection
---------------
Every service supports `fail_next("files.create", status=403,
reason="rateLimitExceeded", times=2)`, which raises a real `HttpError` from the
next N calls to that method. This is how the retry/backoff branching in
`resilience.py` gets exercised against the code that actually calls it.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import itertools
import re
import threading
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from googleapiclient.errors import HttpError

FOLDER_MIME = "application/vnd.google-apps.folder"

# Stands in for "now" when a permission grant bumps a file's modifiedTime.
# A fixed, obviously-wrong value so a test failure reads unambiguously.
PERMISSION_BUMP_TIME = "2099-12-31T23:59:59Z"
# Distinct from the permission bump so a failing assertion says *which* write
# left the timestamp wrong. Modelling only the permission bump is how the
# comment-ordering bug got past the whole suite: the engine restored the
# timestamp after ACLs, then wrote comments, and the fake never noticed.
COMMENT_BUMP_TIME = "2098-11-30T22:58:58Z"
# A native Google Doc/Sheet/Slide created by uploading exported bytes (the
# only way to rebuild one server_side copy can't just files.copy) forces
# Drive to CONVERT the upload -- measured live: that conversion ignores the
# requested modifiedTime entirely, unlike a plain-file upload, which honours
# it. Distinct value again so a failing assertion says which of the three
# writes left the timestamp wrong.
NATIVE_IMPORT_TIME = "2097-06-15T09:30:00Z"


# ======================================================================
# Error plumbing
# ======================================================================
class FakeResp(dict):
    """Stands in for httplib2.Response: dict-like, plus a .status attribute."""

    def __init__(self, status: int, headers: Optional[dict] = None):
        super().__init__(headers or {})
        self.status = status
        self.reason = "fake"


def http_error(status: int, reason: str = "", message: str = "", uri: str | None = None) -> HttpError:
    body = (
        '{"error":{"code":%d,"message":"%s","errors":[{"reason":"%s","message":"%s"}]}}'
        % (status, message or reason, reason, message or reason)
    ).encode()
    return HttpError(FakeResp(status), body, uri=uri)


NO_SUCH = {      # Google's words for an account without a licence, or with the service switched off for it
    "gmail": (400, "failedPrecondition", "Mail service not enabled"),
    "drive": (401, "authError", "Active session is invalid. Error code: 4"),
    "calendar": (403, "notACalendarUser", "The user must be signed up for Google Calendar."),
    "tasks": (404, "notFound", "Not Found", "https://tasks.googleapis.com/tasks/v1/users/@me/lists?maxResults=100&alt=json")}


# ======================================================================
# Base service
# ======================================================================
def _asked_for(fields: str) -> dict:
    """Google's partial-response syntax, "a,b(c,d/e)", as nested dicts; an empty one means all of it."""
    out: dict = {}
    stack, name = [out], ""

    def close():
        nonlocal name
        node = stack[-1]
        for part in (x for x in name.strip().split("/") if x):
            node = node.setdefault(part, {})
        name = ""
        return node
    for ch in fields:
        if ch == "(":
            stack.append(close())
        elif ch in ",)":
            if name.strip():
                close()
            if ch == ")":
                stack.pop()
        else:
            name += ch
    if name.strip():
        close()
    return out


def _only_asked_for(value, kw: dict):
    """Google answers with the fields a request names and no others. The stand-ins gave everything: code that read a
    share's expirationTime without ever asking for it passed its tests, and lost the end date live (lesson 230)."""
    def cut(v, want):
        if not want or "*" in want:
            return v
        if isinstance(v, list):
            return [cut(x, want) for x in v]
        return {k: cut(v[k], sub) for k, sub in want.items() if k in v} if isinstance(v, dict) else v
    if not isinstance(value, dict) or "error" in value:
        return value
    if isinstance(kw.get("fields"), str):
        value = cut(value, _asked_for(kw["fields"]))
    person = kw.get("personFields") or kw.get("readMask")
    if isinstance(person, str):      # People: the fields of each person, not of the reply
        keep = dict.fromkeys(["resourceName", "etag", *(x.strip() for x in person.split(","))], {})
        value = cut(value, keep) if "resourceName" in value else {
            k: cut(v, keep) if k in ("connections", "otherContacts") else v for k, v in value.items()}
    return value


class _Call:
    """A pending request. `.execute()` is where recording and faults happen."""

    def __init__(self, svc: "FakeService", name: str, fn: Callable, kwargs: dict):
        self.svc, self.name, self.fn, self.kwargs = svc, name, fn, kwargs
        self.headers: dict = {}          # as on a real HttpRequest; "Range" is honoured

    def execute(self, num_retries: int = 0):
        rng = self.headers.get("Range")
        self.svc.calls.append((self.name, dict(self.kwargs, **({"Range": rng} if rng else {}))))
        self.svc._maybe_fail(self.name)
        if getattr(self.svc, "viewer", None):
            self.svc.turn_away(self.kwargs)
        out = _only_asked_for(self.fn(**self.kwargs), self.kwargs)
        if rng and isinstance(out, (bytes, bytearray)):
            first, last = (int(x) for x in rng.split("=", 1)[1].split("-"))
            out = out[first:last + 1]
        return out


class FakeProcessKilled(BaseException):
    """A hard process stop that bypasses the seeders' per-item error handlers."""


class FakeService:
    def __init__(self, owner: str, tenant: str):
        self.owner = owner
        self.tenant = tenant
        self.calls: list[tuple[str, dict]] = []
        self._faults: dict[str, deque] = defaultdict(deque)
        self._delayed_faults: dict[str, deque] = defaultdict(deque)
        self._fault_lock = threading.Lock()
        self._ids = itertools.count(1)

    # -- introspection helpers used by tests ----------------------------
    def calls_to(self, name: str) -> list[dict]:
        return [kw for n, kw in self.calls if n == name]

    def call_count(self, name: str) -> int:
        return len(self.calls_to(name))

    def reset_calls(self) -> None:
        self.calls.clear()

    # -- fault injection ------------------------------------------------
    def fail_next(self, method: str, status: int = 403,
                  reason: str = "rateLimitExceeded", times: int = 1) -> None:
        with self._fault_lock:
            for _ in range(times):
                self._faults[method].append(http_error(status, reason))

    def fail_after(self, method: str, successful_calls: int, status: int = 500,
                   reason: str = "backendError", times: int = 1) -> None:
        """Inject a fault after N successful calls to model a mid-pass kill point."""
        if successful_calls < 0:
            raise ValueError("successful_calls must be non-negative")
        with self._fault_lock:
            for _ in range(times):
                self._delayed_faults[method].append([successful_calls, http_error(status, reason)])

    def kill_after(self, method: str, successful_calls: int) -> None:
        """Raise a BaseException after N successful calls to model a SIGKILL/restart boundary."""
        if successful_calls < 0:
            raise ValueError("successful_calls must be non-negative")
        with self._fault_lock:
            self._delayed_faults[method].append(
                [successful_calls, FakeProcessKilled(f"fake process killed at {method}")])

    def _maybe_fail(self, name: str) -> None:
        with self._fault_lock:
            q = self._faults.get(name)
            if q:
                error = q.popleft()
                raise error
            delayed = self._delayed_faults.get(name)
            if delayed:
                remaining, error = delayed[0]
                if remaining == 0:
                    delayed.popleft()
                    raise error
                delayed[0][0] -= 1

    def _new_id(self, prefix: str) -> str:
        return f"{prefix}-{self.tenant}-{next(self._ids)}"


# ======================================================================
# DRIVE
# ======================================================================
_Q_PARENT = re.compile(r"'([^']+)'\s+in\s+parents")
_Q_APPPROP = re.compile(r"appProperties has \{ key='([^']+)' and value='([^']*)' \}")


_ROLES = ("reader", "commenter", "writer", "fileOrganizer", "organizer", "owner")
# Read live on infinex's shared drive (31 Dec 2026): a new one has them all, and all of them off.
_RESTRICTIONS = {"copyRequiresWriterPermission": False, "domainUsersOnly": False, "driveMembersOnly": False,
                 "adminManagedRestrictions": False, "sharingFoldersRequiresOrganizerPermission": False,
                 "downloadRestriction": {"restrictedForReaders": False, "restrictedForWriters": False}}


# {a former address: what that account is called now}. "If you kept the old email address as an email alias, previously shared
# items list the users' old address" (Google's page on changing an address): one person, whichever of the two is shown.
CALLED: dict = {}


def _who(p: dict) -> tuple:
    who = (p.get("emailAddress") or p.get("domain") or "").lower()
    return p.get("type"), CALLED.get(who, who)


class FakeDrive(FakeService):
    """
    Minimal working Drive: files keyed by id, parent pointers, content blobs,
    per-file permission lists.
    """

    inherits = True      # what a folder or a shared drive lets in, everything inside lets in too
    viewer: Optional[str] = None      # who asks (FakeAuth): several people's requests can go to one stand-in


    def __init__(self, owner: str, tenant: str):
        super().__init__(owner, tenant)
        self.store: dict[str, dict] = {}
        self.content: dict[str, bytes] = {}     # binary payloads
        self.exports: dict[str, bytes] = {}     # native-doc export payloads
        self.perms: dict[str, list[dict]] = defaultdict(list)
        self.comment_store: dict[str, list[dict]] = defaultdict(list)
        self.shared_drives: dict[str, dict] = {}
        self.drive_updates_refused = 0      # a drive just made: drives.update says so many times it does not exist
        self.marks: dict[tuple, dict] = defaultdict(dict)      # {(who, item in a shared drive): their star, their colour for it}
        # Server-side copy crosses tenants, so the fake needs a way to reach
        # the other side's store. FakeAuth wires this up.
        self.peer: Optional["FakeDrive"] = None
        self.peers: list["FakeDrive"] = []      # everybody's over there: a shared drive is held by whoever made it
        # Settable per test (e.g. seed_sandbox's storage top-up), rather than
        # the previous hardcoded 0 -- a fixed answer could never exercise
        # "already at target" or "licence cap below the requested target".
        self.storage_usage = 0
        self.storage_limit = 1099511627776   # 1 TiB, the previous constant
        self.display_name = ""      # the person's own name, as their account says it
        # The tenant admin's "Distributing content outside of <org>" set to No one:
        # a move into another tenant's shared drive is refused (_move_across).
        self.distribution_blocked = False
        # The mirror reads Drive's changes feed: every write records the file
        # with a rising sequence (a delete leaves a tombstone), bumps its
        # `version`, and content gets a new revision -- a comment or a grant
        # does not, which is exactly the distinction the mirror has to draw.
        self._seq = 0
        self._changed: dict[str, int] = {}
        self._tomb_drive: dict[str, Optional[str]] = {}
        self._revisions: dict[str, list[dict]] = defaultdict(list)
        self.change_tokens_expired = False
        self.root_id = f"root-{tenant}"
        self.store[self.root_id] = {
            "id": self.root_id, "name": "My Drive", "mimeType": FOLDER_MIME,
            "parents": [], "trashed": False, "modifiedTime": "2020-01-01T00:00:00Z",
            "owners": [{"emailAddress": owner}],
        }

    # -- change journal -------------------------------------------------
    def _mark(self, fid: str) -> None:
        self._seq += 1
        self._changed[fid] = self._seq
        meta = self.store.get(fid)
        if meta is not None:
            meta["version"] = str(int(meta.get("version") or 0) + 1)

    def _new_revision(self, fid: str, by: Optional[str] = None) -> None:
        """`by`: somebody else than the account this service answers for."""
        meta = self.store.get(fid) or {}
        when = meta.get("modifiedTime")
        if when == NATIVE_IMPORT_TIME:      # a version is dated at its write, whatever the file shows (read live, 31 Dec 2026)
            when = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._revisions[fid].append({"id": f"rev{len(self._revisions[fid]) + 1}", "modifiedTime": when,
                                     "lastModifyingUser": {"me": by is None}})
        if fid in self.store and fid in self.content:
            meta["headRevisionId"] = self._revisions[fid][-1]["id"]

    # -- source-side edits, as a person would make them (mirror tests) ------
    def edit_native(self, fid: str, export_bytes: bytes, mtime: str, by: Optional[str] = None) -> None:
        self.exports[fid] = export_bytes
        self.store[fid]["modifiedTime"] = mtime
        self._new_revision(fid, by)
        self._mark(fid)

    def rename(self, fid: str, name: str) -> None:
        self.store[fid]["name"] = name
        self._mark(fid)

    def move(self, fid: str, parent: str) -> None:
        self.store[fid]["parents"] = [parent]
        self._mark(fid)

    def trash(self, fid: str) -> None:
        self.store[fid]["trashed"] = True
        self._mark(fid)

    def comment_on(self, fid: str, content: str, mtime: str, author: str = "Someone") -> None:
        """A comment moves modifiedTime and version, never the revision."""
        self.add_comment(fid, content, author)
        self.store[fid]["modifiedTime"] = mtime
        self._mark(fid)

    def remove_permission(self, fid: str, email: str) -> None:
        self.perms[fid] = [p for p in self.perms[fid] if p.get("emailAddress") != email]
        self._mark(fid)

    def changes(self):
        return _DriveChanges(self)

    def revisions(self):
        return _DriveRevisions(self)

    # -- seeding helpers -------------------------------------------------
    def add_folder(self, name: str, parent: Optional[str] = None,
                   mtime: str = "2024-01-01T00:00:00Z") -> str:
        fid = self._new_id("fld")
        self.store[fid] = {
            "id": fid, "name": name, "mimeType": FOLDER_MIME,
            "parents": [parent or self.root_id], "trashed": False, "createdTime": mtime,
            "modifiedTime": mtime, "owners": [{"emailAddress": self.owner}],
            "capabilities": {"canDownload": True},
        }
        self._mark(fid)
        return fid

    def add_binary(self, name: str, parent: Optional[str] = None,
                   data: bytes = b"hello world",
                   mime: str = "application/pdf",
                   mtime: str = "2024-01-01T00:00:00Z",
                   can_download: bool = True) -> str:
        fid = self._new_id("bin")
        self.content[fid] = data
        self.store[fid] = {
            "id": fid, "name": name, "mimeType": mime,
            "parents": [parent or self.root_id], "trashed": False, "createdTime": mtime,
            "modifiedTime": mtime, "size": str(len(data)),
            "md5Checksum": hashlib.md5(data).hexdigest(),
            "owners": [{"emailAddress": self.owner}],
            "capabilities": {"canDownload": can_download},
        }
        self._new_revision(fid)
        self._mark(fid)
        return fid

    def add_native(self, name: str, parent: Optional[str] = None,
                   kind: str = "document", export_bytes: bytes = b"x" * 100,
                   mtime: str = "2024-01-01T00:00:00Z") -> str:
        fid = self._new_id("nat")
        self.exports[fid] = export_bytes
        self.store[fid] = {
            "id": fid, "name": name,
            "mimeType": f"application/vnd.google-apps.{kind}",
            "parents": [parent or self.root_id], "trashed": False, "createdTime": mtime,
            "modifiedTime": mtime, "owners": [{"emailAddress": self.owner}],
            "capabilities": {"canDownload": True},
        }
        self._new_revision(fid)
        self._mark(fid)
        return fid

    def add_shortcut(self, name: str, target_id: str,
                     parent: Optional[str] = None) -> str:
        fid = self._new_id("sc")
        self.store[fid] = {
            "id": fid, "name": name,
            "mimeType": "application/vnd.google-apps.shortcut",
            "parents": [parent or self.root_id], "trashed": False,
            "modifiedTime": "2024-01-01T00:00:00Z",
            "shortcutDetails": {"targetId": target_id},
            "owners": [{"emailAddress": self.owner}],
            "capabilities": {"canDownload": True},
        }
        self._mark(fid)
        return fid

    def add_permission(self, file_id: str, type_: str, role: str,
                       email: Optional[str] = None, domain: Optional[str] = None,
                       inherited: bool = False,
                       allow_discovery: bool = False) -> dict:
        p = {
            "id": self._new_id("perm"), "type": type_, "role": role,
            "deleted": False, "allowFileDiscovery": allow_discovery,
        }
        if email:
            p["emailAddress"] = email
        if domain:
            p["domain"] = domain
        if inherited:
            p["permissionDetails"] = [{"inherited": True}]
        self.perms[file_id].append(p)
        if file_id in self.store:
            self._mark(file_id)
        return p

    def touch(self, file_id: str, mtime: str,
              data: Optional[bytes] = None, by: Optional[str] = None) -> None:
        """Simulate the user editing a file — drives the delta-pass tests."""
        self.store[file_id]["modifiedTime"] = mtime
        if data is not None:
            self.content[file_id] = data
            self.store[file_id]["size"] = str(len(data))
            self.store[file_id]["md5Checksum"] = hashlib.md5(data).hexdigest()
            self._new_revision(file_id, by)
        self._mark(file_id)

    # -- state assertions for tests --------------------------------------
    def children_of(self, parent_id: str) -> list[dict]:
        return [f for f in list(self.store.values())
                if parent_id in (f.get("parents") or [])]

    def by_name(self, name: str) -> list[dict]:
        return [f for f in list(self.store.values()) if f.get("name") == name]

    def count(self, mime: Optional[str] = None) -> int:
        vals = [f for f in list(self.store.values()) if f["id"] != self.root_id]
        if mime:
            vals = [f for f in vals if f["mimeType"] == mime]
        return len(vals)

    # -- API surface ------------------------------------------------------
    def files(self):
        return _DriveFiles(self)

    def permissions(self):
        return _DrivePermissions(self)

    def about(self):
        return _DriveAbout(self)

    def drives(self):
        return _DriveDrives(self)

    def new_batch_http_request(self, callback=None):
        """Mirror the discovery-doc batch constructor (drive v3 batchPath).

        Imported lazily so tests that monkeypatch
        `googleapiclient.http.BatchHttpRequest` intercept this too -- exactly
        as they would have intercepted the real client's constructor. The
        batch_uri matches the live drive.v3 discovery batchPath, never the
        dead legacy `https://www.googleapis.com/batch`.
        """
        from googleapiclient.http import BatchHttpRequest

        return BatchHttpRequest(
            callback=callback,
            batch_uri="https://www.googleapis.com/batch/drive/v3",
        )

    def comments(self):
        return _DriveComments(self)

    # -- who can open what -------------------------------------------------
    def above(self, fid: str) -> list[str]:
        """What an item lies in, its own folder first, up to My Drive or the shared drive."""
        out: list[str] = []
        while (up := ((self.store.get(fid) or {}).get("parents") or [None])[0]) and up not in out:
            out.append(up)
            fid = up
        return out

    def drive_of(self, fid: str) -> Optional[str]:
        """The shared drive an item lies in; one this Drive does not hold, where a test stored it."""
        return next((d for d in self.above(fid) if d in self.shared_drives), None) or (self.store.get(fid) or {}).get("driveId")

    def access(self, fid: str) -> list[dict]:
        """permissions.list as Google answers it: whom the item was shared with and whom its folders and its shared drive
        let in, one entry a person, with the best role and where each comes from. `perms` holds what was given where."""
        out: dict[tuple, dict] = {}
        closed = False
        for place in [fid, *(self.above(fid) if self.inherits else ())]:
            for p in self._given(place):
                p = copy.deepcopy(p)
                if place != fid and p.get("role") == "owner":      # a folder's owner may edit what others put into it
                    p["role"] = "writer"
                p.setdefault("permissionDetails", [{
                    "permissionType": "member" if place in self.shared_drives else "file", "role": p.get("role"),
                    "inherited": place != fid, **({"inheritedFrom": place} if place != fid and self.drive_of(fid) else {})}])
                if closed and p.get("role") != "organizer":      # sees that it is there and cannot open it; what is in it, not even that
                    if not (self.store.get(fid) or {}).get(LIMITED) or _who(p) in out:
                        continue
                    p.update(role="reader", view="metadata")
                first = out.setdefault(_who(p), p)
                if first is not p:
                    first["permissionDetails"] += p["permissionDetails"]
                    better = lambda x: (_ROLES.index(x["role"]) if x.get("role") in _ROLES else -1, x.get("expirationTime") or "9")
                    if better(p) > better(first):
                        first["role"] = p.get("role")
                        first.update({k: p.get(k) for k in ("expirationTime",) if k in first or k in p})
            closed = closed or bool((self.store.get(place) or {}).get(LIMITED))
        return list(out.values())

    def _given(self, fid: str) -> list[dict]:
        """What was given on the item itself, its owner first."""
        got = self.perms.get(fid, [])
        whose = ((self.store.get(fid) or {}).get("owners") or [{}])[0].get("emailAddress")
        top = fid.startswith("root-")      # that an item lies at the top of somebody's Drive opens it to nobody
        if not whose or top or self.drive_of(fid) or any(p.get("role") == "owner" for p in got):
            return got
        return [{"id": f"owner-{whose}", "type": "user", "role": "owner", "emailAddress": whose}, *got]

    def hidden(self, fid: str) -> bool:
        """To whoever is not in a shared drive, nothing in it exists: infinexcreation.com's administrator was told so of two
        files that lie in "DM Plans" (1 Jan 2027, lesson 268). A drive whose members no test named is open."""
        let_in = [_who(p) for p in self.access(fid)] if self.viewer and (fid in self.shared_drives or self.drive_of(fid)) else []
        return bool(let_in) and ("user", (self.viewer or "").lower()) not in let_in and all(kind == "user" for kind, _ in let_in)

    def turn_away(self, kw: dict) -> None:
        if kw.get("driveId") in self.shared_drives and not kw.get("useDomainAdminAccess") and self.hidden(kw["driveId"]):
            raise http_error(403, "teamDriveMembershipRequired", "The attempted action requires shared drive membership.")
        fid = kw.get("fileId") or ""      # an administrator's own way in opens the drive, never what lies in it
        if self.hidden(fid) and not (kw.get("useDomainAdminAccess") and fid in self.shared_drives):
            raise http_error(404, "notFound", f"File not found: {fid}.")

    def shown(self, meta: dict) -> dict:
        """An item as files.list and files.get give it."""
        f, drive = copy.deepcopy(meta), self.drive_of(meta["id"])
        if self.binned(meta["id"]):
            f["trashed"] = True
        if f.get("mimeType") != FOLDER_MIME:      # a ban for editors is one for viewers too, and Google always says both
            f["downloadRestrictions"] = {"itemDownloadRestriction": {
                "restrictedForReaders": bool(f.get("copyRequiresWriterPermission") or f.get("editorsBanned")),
                "restrictedForWriters": bool(f.pop("editorsBanned", False))}}
            if f["downloadRestrictions"]["itemDownloadRestriction"]["restrictedForReaders"]:
                f["copyRequiresWriterPermission"] = True
        if not drive:
            f["shared"] = self._shared_flag(f["id"])
            if f.get("owners"):      # one a test stored itself stands
                f.setdefault("ownedByMe", any(o.get("emailAddress") == self.owner for o in f["owners"]))
            return f
        for k in ("owners", "ownedByMe", "shared", "writersCanShare"):      # "Not populated for items in shared drives."
            f.pop(k, None)
        f.update({"starred": False, **dict.fromkeys(["folderColorRgb"] if f.get("mimeType") == FOLDER_MIME else []),
                  **self.marks.get((self.viewer, f["id"]), {})})      # a My Drive is one person's view, and so are its marks
        f.update(driveId=drive, hasAugmentedPermissions=any(
            not d.get("inherited") for p in self.access(f["id"]) for d in p["permissionDetails"]))
        rules = (self.shared_drives.get(drive) or {}).get("restrictions") or {}
        if rules.get("copyRequiresWriterPermission"):      # the drive's own setting reads as each file's
            f["copyRequiresWriterPermission"] = True
        return f

    def binned(self, fid: str) -> bool:
        """Google marks what lies in a binned folder as it marks the folder: `trashed` is "either explicitly or from a trashed
        parent folder" (Drive API, files)."""
        return any((self.store.get(i) or {}).get("trashed") for i in [fid, *self.above(fid)])

    def _shared_flag(self, fid: str) -> bool:
        """
        Drive reports `shared` on every file, and the engine now skips the
        per-file permissions.list when it is False.

        Measured against a live tenant before being encoded here: populated on
        504/504 files, true exactly when a non-owner grant exists. Derived
        rather than stored so it cannot drift from the permission store the
        tests manipulate directly.
        """
        return any(p.get("role") != "owner" for p in self.access(fid))

    def replies(self):
        return _DriveReplies(self)

    def add_comment(self, file_id: str, content: str, author: str = "Someone",
                    created: str = "2024-03-04T05:06:07Z",
                    replies: Optional[list[dict]] = None) -> str:
        cid = self._new_id("cmt")
        self.comment_store[file_id].append({
            "id": cid, "content": content,
            "author": {"displayName": author},
            "createdTime": created, "resolved": False,
            "replies": replies or [],
        })
        return cid


_SETTINGS = ("folderColorRgb", "contentRestrictions", "copyRequiresWriterPermission", "writersCanShare")
LIMITED = "inheritedPermissionsDisabled"      # only whom a folder was shared with itself may open it, and what is in it


def _locked(meta: Optional[dict]) -> bool:
    return any(r.get("readOnly") for r in (meta or {}).get("contentRestrictions") or [])


class _DriveFiles:
    def __init__(self, svc: FakeDrive):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "files.list", self._list, kw)

    def _within_drive(self, f: dict, drive_id: str, _limit: int = 100) -> bool:
        """Is this file anywhere inside `drive_id`, at any depth?

        Bounded, because a fake built by a test can contain a parent cycle
        and an unbounded walk here would hang the suite rather than fail it.
        """
        seen = set()
        stack = list(f.get("parents") or [])
        while stack and len(seen) < _limit:
            pid = stack.pop()
            if pid == drive_id:
                return True
            if pid in seen:
                continue
            seen.add(pid)
            parent = self.s.store.get(pid)
            if parent:
                stack.extend(parent.get("parents") or [])
        return False

    def _list(self, q: str = "", pageSize: int = 100,
              pageToken: Optional[str] = None, corpora: str = "",
              driveId: str = "", includeItemsFromAllDrives: bool = False, **_):
        rows = [f for f in list(self.s.store.values()) if f["id"] != self.s.root_id]
        rows = [f for f in rows if not (self.s.hidden(f["id"]) if includeItemsFromAllDrives else self.s.drive_of(f["id"]))]
        # corpora="drive" SCOPES the search to one shared drive. It does not
        # replace `q`, and treating it as if it did is what this used to do:
        # it filtered to the drive's direct children and returned early,
        # dropping the caller's parent filter on the floor.
        #
        # Written for one narrow caller (checking a staging drive is empty
        # before deleting it, which sends no parent clause), it was then also
        # reached by _list_children walking a shared drive -- which does send
        # one. Every level of that walk got back the drive's children instead
        # of the folder's, including the folder itself, so the walk recursed
        # into the same folder until max_recursion_depth cut it off at 200: a
        # 4-item store producing 200 list calls, and a test failure that read
        # as "4 files migrated instead of 2".
        #
        # Scoping is also transitive in the real API -- a file nested three
        # folders deep is still in the drive -- so membership walks up the
        # parent chain rather than checking for a direct link.
        if corpora == "drive" and driveId:
            rows = [f for f in rows if self._within_drive(f, driveId)]
        m = _Q_PARENT.search(q or "")
        if m:
            # _create() resolves the "root" alias to self.s.root_id when
            # STORING a file's parents (matching the real API's behaviour),
            # so a query using the same "root" alias has to resolve it the
            # same way or it can never match anything. Caught by reset_drive's
            # own query, which real code sends literally as "'root' in
            # parents" -- there was no prior test exercising reset_drive
            # against this fake at all to have caught it sooner.
            wanted = self.s.root_id if m.group(1) == "root" else m.group(1)
            rows = [f for f in rows if wanted in (f.get("parents") or [])]
        if "trashed = false" in (q or "") or "trashed=false" in (q or ""):
            rows = [f for f in rows if not self.s.binned(f["id"])]
        either = re.search(r"\(starred = true or mimeType = '([^']+)'\)", q or "")
        if either:
            rows = [f for f in rows if f.get("mimeType") == either[1] or self.s.shown(f).get("starred")]
            q = q.replace(either[0], "")
        kinds = re.findall(r"mimeType\s*=\s*'([^']+)'", q or "")
        if kinds:
            rows = [f for f in rows if f.get("mimeType") in kinds]
        for k, v in _Q_APPPROP.findall(q or ""):
            rows = [f for f in rows if (f.get("appProperties") or {}).get(k) == v]
        mine = lambda f: not self.s.drive_of(f["id"]) and any(      # noqa: E731 - nobody owns what is in a shared drive
            o.get("emailAddress") == self.s.owner for o in f.get("owners", []))
        if "not 'me' in owners" in (q or ""):
            rows = [f for f in rows if not mine(f)]
        elif "'me' in owners" in (q or ""):
            rows = [f for f in rows if mine(f)]
        if "sharedWithMe" in (q or ""):
            # The engine's external-share walk asks for the user's "Shared
            # with me" space: files the requester can see but does not own.
            rows = [f for f in rows
                    if not any(o.get("emailAddress") == self.s.owner
                               for o in f.get("owners", []))
                    and self.s._shared_flag(f["id"])]
        rows.sort(key=lambda f: (f["mimeType"] != FOLDER_MIME, f["name"]))

        start = int(pageToken or 0)
        page = rows[start: start + pageSize]
        # Drive returns `shared` on every file of a My Drive, and the engine skips
        # the per-file permissions.list when it is False. Verified against a live
        # tenant (504/504 populated) rather than assumed -- the whole reason
        # this fake can be trusted on the point.
        out: dict[str, Any] = {"files": [self.s.shown(f) for f in page]}
        for f in out["files"]:
            # Drive returns the grants inline on files.list too -- measured
            # live at 96/96 files, with counts matching permissions.list
            # exactly (contract_probe: "files.list returns permissions
            # inline"). The engine deliberately does not rely on it, because
            # permissionDetails is absent there, but acl_audit does: it needs
            # who-can-reach-this, not how the grant arrived.
            if "shared" in f:
                f["permissions"] = [{k: v for k, v in p.items() if k != "permissionDetails"} for p in self.s.access(f["id"])]
        if start + pageSize < len(rows):
            out["nextPageToken"] = str(start + pageSize)
        return out

    def get(self, **kw):
        return _Call(self.s, "files.get", self._get, kw)

    def _get(self, fileId: str, **_):
        if fileId == "root":
            return copy.deepcopy(self.s.store[self.s.root_id])
        if fileId in self.s.shared_drives:      # a shared drive's id is its top folder's too
            return {"id": fileId, "name": "Drive", "mimeType": FOLDER_MIME, "driveId": fileId, "trashed": False}
        if fileId not in self.s.store:
            raise http_error(404, "notFound", f"File not found: {fileId}")
        return self.s.shown(self.s.store[fileId])

    def get_media(self, **kw):
        return _Call(self.s, "files.get_media", self._get_media, kw)

    def _get_media(self, fileId: str, **_):
        if fileId not in self.s.content:
            raise http_error(403, "cannotDownloadFile", "no binary content")
        return self.s.content[fileId]

    def export_media(self, **kw):
        return _Call(self.s, "files.export_media", self._export, kw)

    def _export(self, fileId: str, mimeType: str = "", **_):
        if fileId not in self.s.exports:
            raise http_error(403, "fileNotExportable", "not a native doc")
        return self.s.exports[fileId]

    def create(self, **kw):
        return _Call(self.s, "files.create", self._create, kw)

    def _create(self, body: dict, media_body=None, fields: str = "",
                **_):
        assert LIMITED not in body, "Google documents limited access for files.update only"
        assert "downloadRestrictions" not in body, "Google documents a ban for editors for files.update only"
        fid = self.s._new_id("new")
        # "root" is a real-API alias for the impersonated user's My Drive;
        # resolve it to the concrete id so parent-scoped queries still match.
        parents = [self.s.root_id if p == "root" else p
                  for p in (body.get("parents") or [])]
        meta = {
            "id": fid,
            "name": body.get("name", "Untitled"),
            "mimeType": body.get("mimeType"),
            "parents": parents,
            "modifiedTime": body.get("modifiedTime") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "createdTime": body.get("createdTime") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),      # Drive keeps one it is given
            "description": body.get("description"),
            "starred": body.get("starred", False),
            "trashed": False,
            "owners": [{"emailAddress": self.s.owner}],
            "capabilities": {"canDownload": True},
        }
        if parents and parents[0] in self.s.shared_drives:
            meta["driveId"] = parents[0]          # in a shared drive: the drive owns it
            meta["owners"] = []
        meta.update({k: body[k] for k in _SETTINGS if k in body})
        if body.get("shortcutDetails"):
            meta["shortcutDetails"] = body["shortcutDetails"]
        if body.get("appProperties"):
            meta["appProperties"] = dict(body["appProperties"])

        result = {"id": fid}
        if media_body is not None:
            data = (media_body.read_all() if hasattr(media_body, "read_all")
                    else media_body.getbytes(0, media_body.size()))    # MediaInMemoryUpload
            self.s.content[fid] = data
            meta["size"] = str(len(data))
            if not meta["mimeType"]:
                meta["mimeType"] = getattr(media_body, "mimetype", None)
            # Native conversion: Drive stores a Google doc, which has no md5.
            if str(meta["mimeType"]).startswith("application/vnd.google-apps."):
                self.s.exports[fid] = data
                self.s.content.pop(fid, None)
                meta.pop("size", None)
                # Measured, not assumed: the convert-on-upload ignores the
                # modifiedTime the caller asked for.
                meta["modifiedTime"] = NATIVE_IMPORT_TIME
            else:
                meta["md5Checksum"] = hashlib.md5(data).hexdigest()
                result["md5Checksum"] = meta["md5Checksum"]
                result["size"] = meta["size"]
        elif str(meta.get("mimeType") or "").startswith("application/vnd.google-apps."):
            # A native file created with no media body (e.g. a blank Slides
            # deck) is still a real, exportable Google file — just empty.
            self.s.exports[fid] = b""
        self.s.store[fid] = meta
        if fid in self.s.content or fid in self.s.exports:
            self.s._new_revision(fid)
        self.s._mark(fid)
        # Real Drive's create response echoes the field back whenever it's
        # requested, honoured or not -- the fake does too, so the engine's
        # own "did it stick" check has something real to compare against.
        result["modifiedTime"] = meta["modifiedTime"]
        return result

    def copy(self, **kw):
        return _Call(self.s, "files.copy", self._copy, kw)

    def _copy(self, fileId: str, body: Optional[dict] = None, **_):
        """
        Server-side copy. The real API can copy across a tenant boundary into
        a shared drive the caller organises, so the fake resolves the
        destination through `peer` when the parent isn't local.
        """
        body = body or {}
        assert LIMITED not in body, "Google documents limited access for files.update only"
        assert "downloadRestrictions" not in body, "Google documents a ban for editors for files.update only"
        src = self.s
        if fileId not in src.store:
            raise http_error(404, "notFound", fileId)
        meta = src.store[fileId]

        parents = list(body.get("parents") or [])
        # A staging-drive parent lives on the peer (target) side.
        dest = next((p for p in (src.peer, *src.peers) if parents and p is not None and parents[0] in p.shared_drives), src)

        new_id = dest._new_id("copy")
        new_meta = {
            "id": new_id,
            "name": body.get("name", meta.get("name")),
            "mimeType": meta.get("mimeType"),
            "parents": parents,
            "modifiedTime": body.get("modifiedTime") or meta.get("modifiedTime"),
            "description": body.get("description") or meta.get("description"),
            "trashed": False,
            # Files inside a shared drive have no individual owner; a copy into a My Drive is the copier's.
            "owners": [] if parents and parents[0] in dest.shared_drives else [{"emailAddress": dest.owner}],
            "driveId": parents[0] if parents and parents[0] in dest.shared_drives else None,
            "capabilities": {"canDownload": True},
        }
        new_meta.update({k: body[k] for k in _SETTINGS if k in body})
        if body.get("appProperties"):
            new_meta["appProperties"] = dict(body["appProperties"])
        new_meta["createdTime"] = body.get("createdTime") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        result = {"id": new_id}
        if fileId in src.content:
            data = src.content[fileId]
            dest.content[new_id] = data
            new_meta["size"] = str(len(data))
            new_meta["md5Checksum"] = hashlib.md5(data).hexdigest()
            result["md5Checksum"] = new_meta["md5Checksum"]
        if fileId in src.exports:
            # Native stays native -- no OOXML round trip. And, measured live on a
            # 300-user run, a native copy keeps the COPY's time whatever the copy
            # asks for (the item-by-item tally found a quarter of files like this).
            dest.exports[new_id] = src.exports[fileId]
            new_meta["modifiedTime"] = NATIVE_IMPORT_TIME
        dest.store[new_id] = new_meta
        if new_id in dest.content or new_id in dest.exports:
            dest._new_revision(new_id, None if dest is src else src.owner)
        for form in [f for f in list(src.store.values()) if f.get("linkedSheetId") == fileId] if dest is src else []:
            # The Form that writes into a Sheet is copied along with it (read live, 31 Dec 2026, lesson 232).
            side = dest.add_native(f"Copy of {form['name']}", kind="form")
            dest.store[side]["linkedSheetId"] = new_id
        dest._mark(new_id)
        return result

    def update(self, **kw):
        return _Call(self.s, "files.update", self._update, kw)

    def _move_across(self, fileId: str, drive: str) -> dict:
        """A move into a shared drive of the OTHER tenant: the same file, same id, its
        content, revisions, comments and direct grants, leaves this tenant for that
        drive, owned by the drive now. Refused when this tenant's admin blocks it."""
        src, dst = self.s, self.s.peer
        if src.distribution_blocked:
            raise http_error(403, "insufficientFilePermissions",
                             "The user does not have sufficient permissions for this file.")
        meta = src.store.pop(fileId)
        meta.update(parents=[drive], driveId=drive, owners=[])
        dst.store[fileId] = meta
        for attr in ("content", "exports", "perms", "comment_store", "_revisions"):
            here = getattr(src, attr)
            if fileId in here:
                getattr(dst, attr)[fileId] = here.pop(fileId)
        dst.perms[fileId] = [p for p in dst.perms.get(fileId, []) if p.get("role") != "owner"]
        src._seq += 1
        src._changed[fileId] = src._seq          # gone, as the source's change feed says
        dst._mark(fileId)
        return {"id": fileId}

    def _move_out_of_peer_drive(self, fileId: str, to: str) -> dict:
        """The OTHER tenant's shared drive holds the file and THIS tenant's user is a member of it:
        they take it out into their own Drive. Refused when that tenant blocks distribution, and a
        non-member does not even see the file."""
        peer = self.s.peer
        meta = peer.store[fileId]
        did = meta.get("driveId")
        if not did or not any(p.get("emailAddress") == self.s.owner for p in peer.perms.get(did, [])):
            raise http_error(404, "notFound", fileId)
        if peer.distribution_blocked:
            raise http_error(403, "insufficientFilePermissions",
                             "The user does not have sufficient permissions for this file.")
        peer.store.pop(fileId)
        meta.update(parents=[to], driveId=None, owners=[{"emailAddress": self.s.owner}])
        self.s.store[fileId] = meta
        for attr in ("content", "exports", "perms", "comment_store", "_revisions"):
            here = getattr(peer, attr)
            if fileId in here:
                getattr(self.s, attr)[fileId] = here.pop(fileId)
        peer._seq += 1
        peer._changed[fileId] = peer._seq
        self.s._mark(fileId)
        return {"id": fileId}

    def _update(self, fileId: str, body: Optional[dict] = None,
                media_body=None, addParents: str = "",
                removeParents: str = "", **_):
        if (addParents and fileId not in self.s.store and self.s.peer is not None
                and (self.s.peer.store.get(fileId) or {}).get("driveId") == addParents):
            # A resend of a move into the other tenant's drive that already landed (its reply was lost):
            # the file is where the request puts it, so it is the same move again, not a move back.
            return {"id": fileId}
        if (addParents and fileId not in self.s.store and self.s.peer is not None
                and fileId in self.s.peer.store):
            return self._move_out_of_peer_drive(fileId, addParents)
        if (addParents and fileId in self.s.store and self.s.peer is not None
                and addParents in self.s.peer.shared_drives):
            return self._move_across(fileId, addParents)
        if fileId not in self.s.store:
            raise http_error(404, "notFound", fileId)
        meta = self.s.store[fileId]
        up, seen = list(addParents.split(",") if addParents else []), set()
        while up:      # Google keeps folders a tree
            p = up.pop()
            if p == fileId and meta.get("mimeType") == FOLDER_MIME:
                raise http_error(403, "cannotMoveIntoItself", "a folder cannot be moved into itself")
            if p not in seen:
                seen.add(p)
                up += (self.s.store.get(p) or {}).get("parents") or []
        if (ban := (body or {}).get("downloadRestrictions")) or "copyRequiresWriterPermission" in (body or {}):
            assert not (ban and "copyRequiresWriterPermission" in body), "Google: the two forms of the ban might conflict"
            ban = (ban or {"itemDownloadRestriction": {"restrictedForReaders": body.get("copyRequiresWriterPermission"),
                                                       "restrictedForWriters": bool(meta.get("editorsBanned")) and body.get(
                                                           "copyRequiresWriterPermission")}})["itemDownloadRestriction"]
            if meta.get("mimeType") == FOLDER_MIME:
                raise http_error(403, "insufficientFilePermissions", "a folder has no download ban of its own")
            meta["editorsBanned"] = bool(ban["restrictedForWriters"])
            meta["copyRequiresWriterPermission"] = bool(ban["restrictedForReaders"] or ban["restrictedForWriters"])
            body = {k: v for k, v in body.items() if k not in ("downloadRestrictions", "copyRequiresWriterPermission")}
        if (body or {}).get(LIMITED) and meta.get("mimeType") != FOLDER_MIME:
            raise http_error(403, "cannotDisableInheritedPermissions", "limited access isn't available for files")
        if _locked(meta) and (media_body is not None or "name" in (body or {})):
            raise http_error(403, "fileLockedError", "a locked file takes no new content and no new title")
        # The move out of staging does not take a native file's modifiedTime
        # either (live); a plain update afterwards does.
        moving_native = bool(removeParents) and fileId in self.s.exports
        for k in ("name", "modifiedTime", "description", "starred", "trashed", LIMITED, *_SETTINGS):
            if body and k in body and not (k == "modifiedTime" and moving_native):
                meta[k] = body[k]
        if body and body.get("appProperties"):
            meta.setdefault("appProperties", {}).update(body["appProperties"])

        # Re-parenting. Moving out of a shared drive is what confers real
        # ownership on the impersonated user, so mirror that here.
        if addParents or removeParents:
            parents = list(meta.get("parents") or [])
            for p in (removeParents or "").split(","):
                if p and p in parents:
                    parents.remove(p)
            for p in (addParents or "").split(","):
                if p and p not in parents:
                    parents.append(p)
            meta["parents"] = parents
            if removeParents and removeParents in self.s.shared_drives:
                meta["driveId"] = None
                meta["owners"] = [{"emailAddress": self.s.owner}]

        if body and self.s.drive_of(fileId):
            self.s.marks[self.s.viewer, fileId].update({k: body[k] for k in ("starred", "folderColorRgb") if k in body})
        result = {"id": fileId, "modifiedTime": meta.get("modifiedTime")}
        if media_body is not None:
            data = media_body.read_all()
            if str(meta.get("mimeType", "")).startswith(
                "application/vnd.google-apps."
            ):
                self.s.exports[fileId] = data
                # Measured on dharan's delta (25 Nov 2026): a re-import into a native file ignores the
                # modifiedTime asked for in the same call, as a native create does.
                meta["modifiedTime"] = result["modifiedTime"] = NATIVE_IMPORT_TIME
            else:
                self.s.content[fileId] = data
                meta["size"] = str(len(data))
                meta["md5Checksum"] = hashlib.md5(data).hexdigest()
                result["md5Checksum"] = meta["md5Checksum"]
                result["size"] = meta["size"]
            self.s._new_revision(fileId)
        self.s._mark(fileId)
        result["version"] = meta.get("version")
        return result

    def delete(self, **kw):
        return _Call(self.s, "files.delete", self._delete, kw)

    def _delete(self, fileId: str, **_):
        """
        Whole-file/folder deletion, previously entirely absent from this
        fake -- calling `drive.files().delete()` raised AttributeError,
        which reset_drive()'s own try/except swallowed silently. Its outer
        `while True` then re-listed the same never-actually-deleted folder
        every iteration and looped forever: nothing had ever exercised
        reset_drive() against this fake to catch it before now.

        Deleting a folder in real Drive recursively removes its whole
        subtree (a folder is not a symlink; children hold their parent's id
        by reference and nothing else keeps them alive), so this walks the
        store and removes every descendant too -- not just the id passed in.
        """
        if fileId not in self.s.store:
            return {}
        to_remove = [fileId]
        frontier = [fileId]
        while frontier:
            current = frontier.pop()
            children = [f["id"] for f in list(self.s.store.values())
                       if current in (f.get("parents") or [])]
            to_remove.extend(children)
            frontier.extend(children)
        for fid in to_remove:
            self.s._tomb_drive[fid] = (self.s.store.get(fid) or {}).get("driveId")
            self.s._seq += 1
            self.s._changed[fid] = self.s._seq
            self.s.store.pop(fid, None)
            self.s.content.pop(fid, None)
            self.s.exports.pop(fid, None)
            self.s.perms.pop(fid, None)
            self.s.comment_store.pop(fid, None)
        return {}


class _DriveChanges:
    """Drive's change feed: everything written since a page token, a delete as
    `removed`. `change_tokens_expired` stands in for a token Drive will no longer
    accept, which the mirror answers with a full re-scan."""

    def __init__(self, svc: FakeDrive):
        self.s = svc

    def getStartPageToken(self, **kw):
        return _Call(self.s, "changes.getStartPageToken",
                     lambda **_: {"startPageToken": str(self.s._seq)}, kw)

    def list(self, **kw):
        return _Call(self.s, "changes.list", self._list, kw)

    def _list(self, pageToken: str, pageSize: int = 100, driveId: Optional[str] = None, **_):
        if self.s.change_tokens_expired:
            raise http_error(400, "invalid", "Invalid Value: pageToken")
        start = int(pageToken)
        rows = sorted((seq, fid) for fid, seq in list(self.s._changed.items()) if seq > start)
        if driveId:
            files = _DriveFiles(self.s)
            rows = [(q, f) for q, f in rows
                    if (f in self.s.store and files._within_drive(self.s.store[f], driveId))
                    or (f not in self.s.store and self.s._tomb_drive.get(f) == driveId)]
        page = rows[:pageSize]
        out: dict[str, Any] = {"changes": [
            {"fileId": f, "removed": f not in self.s.store,
             **({"file": copy.deepcopy(self.s.store[f])} if f in self.s.store else {})}
            for _q, f in page]}
        if len(rows) > pageSize:
            out["nextPageToken"] = str(page[-1][0])
        else:
            out["newStartPageToken"] = str(self.s._seq)
        return out


class _DriveRevisions:
    def __init__(self, svc: FakeDrive):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "revisions.list", self._list, kw)

    def _list(self, fileId: str, **_):
        return {"revisions": copy.deepcopy(self.s._revisions.get(fileId, []))}


class _DrivePermissions:
    def __init__(self, svc: FakeDrive):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "permissions.list", self._list, kw)

    def _list(self, fileId: str, useDomainAdminAccess: bool = False, **_):
        if not any(fileId in known for known in (self.s.store, self.s.shared_drives, self.s.perms)):
            raise http_error(404, "notFound", f"File not found: {fileId}.")
        people = self.s.access(fileId)
        if self.s.viewer and not useDomainAdminAccess and (fileId in self.s.shared_drives or self.s.drive_of(fileId)) and any(
                _who(p) == ("user", self.s.viewer.lower()) and p.get("role") in ("reader", "commenter") for p in people):
            # "Can access detailed file permissions": not a commenter, not a reader (Google's table of roles).
            raise http_error(403, "insufficientFilePermissions", "The user does not have sufficient permissions for this file.")
        return {"permissions": people}

    def create(self, **kw):
        return _Call(self.s, "permissions.create", self._create, kw)

    def _create(self, fileId: str, body: dict, **_):
        if any(_who(p) == _who(body) and not p.get("permissionDetails") for p in self.s.perms[fileId]):
            # A person has one permission on a file. What Google does with a second create is not published and was not
            # measured, so no code may count on it: a changed role is permissions.update.
            raise http_error(400, "alreadyHasAccess", "a second permissions.create for somebody who has access")
        there = next((p for p in self.s.access(fileId) if _who(p) == _who(body)), None)
        lasts = lambda p: p.get("expirationTime") or "9"
        if there and there.get("view") != "metadata" and not self.s.drive_of(fileId) and _ROLES.index(there["role"]) >= _ROLES.index(body["role"]) and lasts(there) >= lasts(body):
            # What the folder gives already is folded into the folder's (60 of 60 files and 28 of 28 folders, infinex,
            # 31 Dec 2026). In a shared drive "you can grant permissions on individual files or folders ... even if the
            # user or group is already a member" (guides/manage-sharing).
            self._moved(fileId)
            return {"id": there["id"]}
        p = dict(body)
        p["id"] = self.s._new_id("perm")
        self.s.perms[fileId].append(p)
        # Real Drive bumps modifiedTime to "now" whenever a grant is applied
        # (verified live). Mirroring that here is what makes the engine's
        # re-assert-after-ACL step testable at all -- without it the fake
        # would happily report a timestamp the real API would have discarded.
        meta = self.s.store.get(fileId)
        if meta is not None:
            meta["modifiedTime"] = PERMISSION_BUMP_TIME
            self.s._mark(fileId)
        return {"id": p["id"]}

    def delete(self, **kw):
        return _Call(self.s, "permissions.delete", self._delete, kw)

    def _own(self, fileId: str, permissionId: str) -> dict:
        for p in self.s.perms[fileId]:
            if p.get("id") == permissionId:
                return p
        if any(p.get("id") == permissionId for p in self.s.access(fileId)):
            raise http_error(403, "cannotModifyInheritedPermission",
                             "You cannot remove or reduce an inherited permission on a child item.")
        raise http_error(404, "notFound", permissionId)

    def _delete(self, fileId: str, permissionId: str, **_):
        self.s.perms[fileId].remove(self._own(fileId, permissionId))
        self._moved(fileId)
        return {}

    def _moved(self, fileId: str) -> None:
        if fileId in self.s.store:
            self.s.store[fileId]["modifiedTime"] = PERMISSION_BUMP_TIME
            self.s._mark(fileId)

    def update(self, **kw):
        return _Call(self.s, "permissions.update", self._update, kw)

    def _update(self, fileId: str, permissionId: str, body: dict, removeExpiration: bool = False, **_):
        p = self._own(fileId, permissionId)
        p.update(body)
        if removeExpiration:
            p.pop("expirationTime", None)
        self._moved(fileId)
        return dict(p)


class _DriveComments:
    """A file's comments are the file's, whoever writes one: a colleague's land where the file lies, if it is shared with them."""

    def __init__(self, svc: FakeDrive):
        self.s = svc

    def _holder(self, fid: str) -> FakeDrive:
        me = ("user", self.s.owner.lower())
        for d in (self.s, *(self.s.peers[0].peers if self.s.peers else ())):
            if fid in d.store and (d is self.s or me in [_who(p) for p in d.perms.get(fid, [])]):
                return d
        raise http_error(404, "notFound", f"File not found: {fid}")

    def list(self, **kw):
        return _Call(self.s, "comments.list", self._list, kw)

    def _list(self, fileId: str, **_):
        return {"comments": copy.deepcopy(self._holder(fileId).comment_store.get(fileId, []))}

    def create(self, **kw):
        return _Call(self.s, "comments.create", self._create, kw)

    def _create(self, fileId: str, body: dict, **_):
        d = self._holder(fileId)
        if _locked(d.store.get(fileId)):
            raise http_error(403, "fileLockedError", "a locked file takes no comments")
        cid = self.s._new_id("cmt")
        entry = {"id": cid, "content": body.get("content", ""),
                "author": {"displayName": self.s.owner}, "replies": []}
        d.comment_store[fileId].append(entry)
        d.store[fileId]["modifiedTime"] = COMMENT_BUMP_TIME
        d._mark(fileId)
        return {"id": cid}


    def update(self, **kw):
        return _Call(self.s, "comments.update", self._update, kw)

    def _update(self, fileId: str, commentId: str, body: dict, **_):
        return self._rewrite(next((c for c in self._holder(fileId).comment_store.get(fileId, []) if c["id"] == commentId), None), fileId, body)

    def _rewrite(self, row: Optional[dict], fileId: str, body: dict) -> dict:
        if row is None:
            raise http_error(404, "notFound", "no such comment")
        d = self._holder(fileId)
        if _locked(d.store.get(fileId)) or row["author"]["displayName"] != self.s.owner:
            raise http_error(403, "insufficientFilePermissions", "only the creator of a comment can edit it")
        row["content"] = body["content"]
        d.store[fileId]["modifiedTime"] = COMMENT_BUMP_TIME
        d._mark(fileId)
        return {"id": row["id"]}


class _DriveReplies(_DriveComments):
    def list(self, **kw):
        raise NotImplementedError("replies.list")

    def _update(self, fileId: str, commentId: str, replyId: str, body: dict, **_):
        replies = next((c.get("replies") or [] for c in self._holder(fileId).comment_store.get(fileId, []) if c["id"] == commentId), [])
        return self._rewrite(next((r for r in replies if r["id"] == replyId), None), fileId, body)

    def create(self, **kw):
        return _Call(self.s, "replies.create", self._create, kw)

    def _create(self, fileId: str, commentId: str, body: dict, **_):
        rid, d = self.s._new_id("rply"), self._holder(fileId)
        d.store[fileId]["modifiedTime"] = COMMENT_BUMP_TIME
        for c in d.comment_store.get(fileId, []):
            if c["id"] == commentId:
                c.setdefault("replies", []).append(
                    {"id": rid, "content": body.get("content", ""), "author": {"displayName": self.s.owner},
                     **({"action": body["action"]} if body.get("action") else {})}
                )
                if body.get("action"):
                    c["resolved"] = body["action"] == "resolve"
        return {"id": rid, "content": body.get("content", ""), "action": body.get("action")}


class _DriveDrives:
    def __init__(self, svc: FakeDrive):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "drives.list", self._list, kw)

    def _list(self, q: str = "", useDomainAdminAccess: bool = False, **_):
        rows = [d for d in self.s.shared_drives.values() if useDomainAdminAccess or not self.s.hidden(d["id"])]
        m = re.search(r"name\s*=\s*'([^']+)'", q or "")
        if m:
            rows = [d for d in rows if d.get("name") == m.group(1)]
        return {"drives": [self._shown(d) for d in rows]}

    def _shown(self, d: dict) -> dict:
        return {**copy.deepcopy(d), "restrictions": {**copy.deepcopy(_RESTRICTIONS), **copy.deepcopy(d.get("restrictions") or {})}}

    def create(self, **kw):
        return _Call(self.s, "drives.create", self._create, kw)

    def _create(self, body: dict, requestId: str = "", **_):
        if "restrictions" in body:      # "Note that restrictions can't be set when creating a shared drive."
            raise http_error(400, "invalid", "restrictions cannot be set when a shared drive is created")
        did = self.s._new_id("sdrive")
        self.s.shared_drives[did] = {"id": did, "name": body.get("name")}
        self.s.perms[did].append({"id": self.s._new_id("perm"), "type": "user", "role": "organizer", "emailAddress": self.s.owner})
        return {"id": did, "name": body.get("name")}

    def update(self, **kw):
        return _Call(self.s, "drives.update", self._update, kw)

    def _update(self, driveId: str, body: dict, **_):
        if self.s.drive_updates_refused or driveId not in self.s.shared_drives:
            self.s.drive_updates_refused = max(0, self.s.drive_updates_refused - 1)
            raise http_error(404, "notFound", f"Shared drive not found: {driveId}")
        d, new = self.s.shared_drives[driveId], copy.deepcopy(body.get("restrictions") or {})
        if {"copyRequiresWriterPermission", "downloadRestriction"} <= set(new):
            raise http_error(400, "invalid", "one download ban or the other, not both")      # they "might conflict" (Google)
        if "downloadRestriction" in new:
            new["copyRequiresWriterPermission"] = any(new["downloadRestriction"].values())
        elif "copyRequiresWriterPermission" in new:
            new["downloadRestriction"] = {"restrictedForReaders": new["copyRequiresWriterPermission"], "restrictedForWriters": False}
        d.update({k: body[k] for k in ("name",) if k in body}, restrictions={**(d.get("restrictions") or {}), **new})
        return self._shown(d)

    def get(self, **kw):
        return _Call(self.s, "drives.get", self._get_drive, kw)

    def _get_drive(self, driveId: str, **_):
        if driveId not in self.s.shared_drives:
            raise http_error(404, "notFound", driveId)
        return self._shown(self.s.shared_drives[driveId])

    def delete(self, **kw):
        return _Call(self.s, "drives.delete", self._delete, kw)

    def _delete(self, driveId: str, **_):
        # The real API refuses to delete a non-empty shared drive; mirroring
        # that keeps the engine's "never delete a drive with files in it"
        # guarantee honest under test.
        contents = [f for f in list(self.s.store.values())
                   if driveId in (f.get("parents") or [])]
        if contents:
            raise http_error(400, "cannotDeleteResource",
                            "cannot delete a non-empty shared drive")
        self.s.shared_drives.pop(driveId, None)
        return {}


class _DriveAbout:
    def __init__(self, svc: FakeDrive):
        self.s = svc

    def get(self, **kw):
        return _Call(self.s, "about.get", self._get, kw)

    def _get(self, **_):
        # storage_usage is THIS user's own Drive usage. On a pooled tenant
        # Google reports the tenant's total as `usage` (the same for every
        # user) and the user's own as `usageInDrive`; pool_usage stands in
        # for the former and, unset, keeps the old one-number behaviour.
        pool = getattr(self.s, "pool_usage", None)
        quota = {"usage": str(self.s.storage_usage if pool is None else pool),
                 "usageInDrive": str(self.s.storage_usage),
                 "usageInDriveTrash": "0"}
        # Real Google API responses OMIT the key entirely for an
        # unlimited-storage plan, rather than sending a null -- str(None)
        # would otherwise become the literal string "None", which is
        # truthy and does not round-trip through int() the way a real
        # absent key does.
        if self.s.storage_limit is not None:
            quota["limit"] = str(self.s.storage_limit)
        return {"user": {"displayName": self.s.display_name or self.s.owner.split("@")[0], "emailAddress": self.s.owner},
                "storageQuota": quota}


# ======================================================================
# GMAIL
# ======================================================================
SYSTEM_LABELS = ["INBOX", "SENT", "DRAFT", "SPAM", "TRASH", "UNREAD",
                 "STARRED", "IMPORTANT", "CHAT", "CATEGORY_PERSONAL"]


def _dated(m: dict) -> str:
    """internalDate, which Google gives for every email: the Date header's, where a test set none."""
    import email as _email
    from email.utils import parsedate_to_datetime
    if m.get("internalDate"):
        return m["internalDate"]
    raw = m.get("raw") or ""
    said = _email.message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))["Date"]
    try:
        return str(int(parsedate_to_datetime(said).timestamp() * 1000))
    except (TypeError, ValueError):
        return "0"


class FakeGmail(FakeService):
    def __init__(self, owner: str, tenant: str):
        super().__init__(owner, tenant)
        self.messages: dict[str, dict] = {}
        self.drafts: dict[str, dict] = {}
        self.chip_hits: dict[str, set] = {}
        self.filters: list[dict] = []
        # Every mailbox has a primary send-as entry for its own address.
        self.send_as: list[dict] = [
            {"sendAsEmail": owner, "isPrimary": True, "signature": ""}
        ]
        self.labels: list[dict] = [
            {"id": n, "name": n, "type": "system"} for n in SYSTEM_LABELS
        ]
        self.vacation_settings: dict = {}
        self.pop_settings: dict = {}
        self.imap_settings: dict = {}
        self.language_settings: dict = {}
        self.auto_forwarding: dict = {}
        self.forwarding_addresses: list[dict] = []
        self.mailbox_delegates: list[dict] = []
        # history.list, for the mirror. A start id below `history_floor` is one
        # Gmail no longer keeps -- it answers 404 and the caller must re-scan.
        self.history: list[dict] = []
        self._hist = 0
        self.history_floor = 0

    def _h(self, kind: str, mid: str, labels: Optional[list[str]] = None) -> None:
        self._hist += 1
        m = self.messages.get(mid, {"id": mid})
        entry: dict = {"message": {"id": mid, "threadId": m.get("threadId", mid),
                                   "labelIds": list(m.get("labelIds") or [])}}
        if labels is not None:
            entry["labelIds"] = list(labels)
        self.history.append({"id": str(self._hist), kind: [entry]})
        m["historyId"] = str(self._hist)      # "the last history record that modified this message"

    def relabel(self, mid: str, add: tuple = (), remove: tuple = ()) -> None:
        labels = self.messages[mid]["labelIds"]
        for l in add:
            if l not in labels:
                labels.append(l)
        for l in remove:
            if l in labels:
                labels.remove(l)
        if add:
            self._h("labelsAdded", mid, list(add))
        if remove:
            self._h("labelsRemoved", mid, list(remove))

    def remove_message(self, mid: str) -> None:
        self._h("messagesDeleted", mid)
        self.messages.pop(mid, None)

    def edit_draft(self, did: str, raw: bytes) -> None:
        """Gmail gives an edited draft a new message id and keeps the draft id."""
        self._hist += 1
        self.drafts[did]["message"] = {"id": self._new_id("dmsg"), "labelIds": ["DRAFT"], "historyId": str(self._hist),
                                       "raw": base64.urlsafe_b64encode(raw).decode("ascii")}

    # -- seeding ---------------------------------------------------------
    def add_message(self, raw: bytes, labels: Optional[list[str]] = None,
                    msg_id: Optional[str] = None, thread_id: Optional[str] = None) -> str:
        mid = msg_id or self._new_id("msg")
        self.messages[mid] = {
            "id": mid,
            "raw": base64.urlsafe_b64encode(raw).decode("ascii"),
            "labelIds": list(labels or ["INBOX"]),
            "threadId": thread_id or mid,
        }
        self._h("messagesAdded", mid)
        return mid

    def add_draft(self, raw: bytes, draft_id: Optional[str] = None) -> str:
        did = draft_id or self._new_id("draft")
        self._hist += 1
        self.drafts[did] = {
            "id": did,
            "message": {"id": did, "historyId": str(self._hist),
                       "raw": base64.urlsafe_b64encode(raw).decode("ascii"),
                       "labelIds": ["DRAFT"]},
        }
        return did

    def set_signature(self, html: str, email: Optional[str] = None) -> None:
        """Set the signature on a send-as entry (defaults to the primary)."""
        target = (email or self.owner).lower()
        for e in self.send_as:
            if (e.get("sendAsEmail") or "").lower() == target:
                e["signature"] = html
                return
        self.send_as.append({"sendAsEmail": email, "isPrimary": False,
                            "signature": html})

    def add_send_as_alias(self, email: str, signature: str = "") -> None:
        self.send_as.append({"sendAsEmail": email, "isPrimary": False,
                            "signature": signature})

    def signature_for(self, email: Optional[str] = None) -> str:
        target = (email or self.owner).lower()
        for e in self.send_as:
            if (e.get("sendAsEmail") or "").lower() == target:
                return e.get("signature", "")
        return ""

    def add_filter(self, criteria: dict, action: dict,
                   filter_id: Optional[str] = None) -> str:
        fid = filter_id or self._new_id("filt")
        self.filters.append({"id": fid, "criteria": criteria, "action": action})
        return fid

    def add_user_label(self, name: str, color: Optional[dict] = None) -> str:
        lid = self._new_id("lbl")
        entry = {"id": lid, "name": name, "type": "user",
                 "labelListVisibility": "labelShow",
                 "messageListVisibility": "show"}
        if color:
            entry["color"] = color
        self.labels.append(entry)
        return lid

    def label_names(self) -> set[str]:
        return {l["name"] for l in self.labels}

    def users(self):
        return _GmailUsers(self)


class _GmailUsers:
    def __init__(self, svc: FakeGmail):
        self.s = svc

    def getProfile(self, **kw):
        return _Call(self.s, "users.getProfile", self._profile, kw)

    def _profile(self, **_):
        return {"emailAddress": self.s.owner,
                "messagesTotal": len(self.s.messages),
                "threadsTotal": len(self.s.messages),
                "historyId": str(self.s._hist)}

    def history(self):
        return _GmailHistory(self.s)

    def messages(self):
        return _GmailMessages(self.s)

    def labels(self):
        return _GmailLabels(self.s)

    def drafts(self):
        return _GmailDrafts(self.s)

    def settings(self):
        return _GmailSettings(self.s)


class _GmailMessages:
    def __init__(self, svc: FakeGmail):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "messages.list", self._list, kw)

    def _list(self, maxResults: int = 100, pageToken: Optional[str] = None,
              q: str = "", includeSpamTrash: bool = False, **_):
        # As Gmail does: the bin is left out unless asked for.
        ids = sorted(i for i, m in list(self.s.messages.items())
                     if includeSpamTrash or "TRASH" not in (m.get("labelIds") or []))
        q = q or ""      # Google's client leaves a None out of the request
        if q.startswith("rfc822msgid:"):
            from email.parser import BytesHeaderParser
            wanted = q.split(":", 1)[1].strip().strip("<>")
            ids = [i for i in ids if str(BytesHeaderParser().parsebytes(
                base64.urlsafe_b64decode(self.s.messages[i]["raw"])).get("Message-ID", "")).strip().strip("<>") == wanted]
        elif q and not q.startswith("newer_than:"):
            ids = [i for i in ids if self._search(q, i, self.s.messages[i])]
        start = int(pageToken or 0)
        page = ids[start: start + maxResults]
        out: dict[str, Any] = {"messages": [{"id": i} for i in page]}
        # As Gmail does (18 Nov 2026): a FULL page carries a token even with nothing after it.
        if page and start + maxResults <= len(ids):
            out["nextPageToken"] = str(start + maxResults)
        return out

    def _search(self, q, mid, m):
        """The few Gmail operators split mail's search uses. A chip (has:drive ...) has
        no bytes to match, so a test lists its hits in `chip_hits`."""
        import re as _re
        term = _re.sub(r"\s*newer_than:\S+", "", q).strip()
        raw = base64.urlsafe_b64decode((m.get("raw") or "") + "=" * (-len(m.get("raw") or "") % 4))
        if term.startswith("has:"):
            return mid in self.s.chip_hits.get(term, ())
        if term == "in:drafts":
            return "DRAFT" in (m.get("labelIds") or [])
        if term == "in:chats":
            return "CHAT" in (m.get("labelIds") or [])
        if term.startswith("in:sent after:"):      # the API takes seconds; internalDate is in milliseconds
            return "SENT" in (m.get("labelIds") or []) and int(_dated(m)) >= int(term.rsplit(":", 1)[1]) * 1000
        if term.startswith("after:"):      # seconds too
            first, last = (int(t.split(":")[1]) * 1000 for t in term.split())
            return first <= int(_dated(m)) < last
        if term.startswith("filename:"):
            ext = term.split(":", 1)[1].encode()
            return bool(_re.search(rb'filename="?[^"\r\n]*\.' + ext + rb'"?', raw, _re.I))
        if term.startswith('"'):
            return term.strip('"').encode().lower() in raw.lower()
        return True

    def get(self, **kw):
        return _Call(self.s, "messages.get", self._get, kw)

    def _get(self, id: str, format: str = "", **_):
        if id not in self.s.messages:
            raise http_error(404, "notFound", id)
        out = {"historyId": "0", **copy.deepcopy(self.s.messages[id])}
        if "sizeEstimate" not in out and out.get("raw"):      # the real API always reports it
            r = out["raw"]
            out["sizeEstimate"] = len(base64.urlsafe_b64decode(r + "=" * (-len(r) % 4)))
        if format in ("metadata", "minimal", "full"):
            out["internalDate"] = _dated(out)
            # What the real API returns for these: the headers parsed out, not the
            # raw bytes. Enough for callers that ask only for a header.
            import email as _email
            raw = out.get("raw") or ""
            msg = _email.message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
            def payload(part):
                result = {"mimeType": part.get_content_type(),
                          "headers": [{"name": k, "value": str(v)} for k, v in part.items()]}
                if part.is_multipart():
                    result["parts"] = [payload(x) for x in part.get_payload()]
                else:
                    data = part.get_payload(decode=True) or b""
                    result["body"] = {"data": base64.urlsafe_b64encode(data).decode(), "size": len(data)}
                return result
            out["payload"] = payload(msg)
            out.pop("raw", None)
        return out

    def insert(self, **kw):
        return _Call(self.s, "messages.insert", self._insert, kw)

    def _insert(self, body: dict, media_body=None,
                internalDateSource: str = "", **_):
        mid = self.s._new_id("ins")
        raw = body.get("raw")
        if raw is None and media_body is not None:
            raw = base64.urlsafe_b64encode(media_body.read_all()).decode("ascii")
        # Threads as the real API has them: a message names an existing thread
        # of this mailbox or starts its own; naming one that is not there fails.
        thread = body.get("threadId")
        if thread and not any(m.get("threadId") == thread for m in list(self.s.messages.values())):
            raise http_error(404, "notFound", f"thread {thread}")
        self.s.messages[mid] = {
            "id": mid, "raw": raw, "labelIds": list(body.get("labelIds") or []),
            "_internalDateSource": internalDateSource, "threadId": thread or mid,
        }
        return {"id": mid, "threadId": thread or mid, "labelIds": body.get("labelIds")}

    def modify(self, **kw):
        return _Call(self.s, "messages.modify", self._modify, kw)

    def _modify(self, id: str, body: dict, **_):
        if id not in self.s.messages:
            raise http_error(404, "notFound", id)
        labels = self.s.messages[id]["labelIds"]
        for l in body.get("addLabelIds") or []:
            if l not in labels:
                labels.append(l)
        for l in body.get("removeLabelIds") or []:
            if l in labels:
                labels.remove(l)
        return {"id": id, "labelIds": list(labels)}

    def batchModify(self, **kw):
        return _Call(self.s, "messages.batchModify", self._batch_modify, kw)

    def _batch_modify(self, body: dict, **_):
        for i in body.get("ids", []):
            if i in self.s.messages:
                self._modify(i, body)
        return {}

    def delete(self, **kw):
        return _Call(self.s, "messages.delete", lambda id, **_: self.s.messages.pop(id, None) and {}, kw)

    def batchDelete(self, **kw):
        return _Call(self.s, "messages.batchDelete", lambda body, **_: [
            self.s.messages.pop(i, None) for i in body.get("ids", [])] and {}, kw)

    def untrash(self, **kw):
        return _Call(self.s, "messages.untrash", lambda id, **_: self._modify(
            id, {"removeLabelIds": ["TRASH"], "addLabelIds": ["INBOX"]}), kw)

    def trash(self, **kw):
        return _Call(self.s, "messages.trash", self._trash, kw)

    def _trash(self, id: str, **_):
        return self._modify(id, {"addLabelIds": ["TRASH"], "removeLabelIds": ["INBOX"]})

    # Guard rail: if the engine ever regresses to import, the test suite
    # should fail loudly rather than silently re-running spam classification.
    def import_(self, **kw):
        raise AssertionError(
            "gmail messages.import must not be used for migration — "
            "it runs spam classification and user filters. Use insert."
        )


class _GmailLabels:
    def __init__(self, svc: FakeGmail):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "labels.list", self._list, kw)

    def _list(self, **_):
        return {"labels": copy.deepcopy(self.s.labels)}

    def create(self, **kw):
        return _Call(self.s, "labels.create", self._create, kw)

    def get(self, **kw):
        return _Call(self.s, "labels.get", self._get, kw)

    def _get(self, id: str, **_):
        """With messagesTotal, as Gmail answers: how many messages carry the label."""
        found = next((copy.deepcopy(l) for l in self.s.labels if l["id"] == id), None)
        if found is None:
            raise http_error(404, "notFound", f"label {id}")
        found["messagesTotal"] = sum(1 for m in list(self.s.messages.values()) if id in (m.get("labelIds") or []))
        return found

    def delete(self, **kw):
        return _Call(self.s, "labels.delete", self._delete, kw)

    def _delete(self, id: str, **_):
        self.s.labels = [l for l in self.s.labels if l["id"] != id]
        return {}

    def patch(self, **kw):
        return _Call(self.s, "labels.patch", self._patch, kw)

    def _patch(self, id: str, body: dict, **_):
        found = next((l for l in self.s.labels if l["id"] == id), None)
        if found is None:
            raise http_error(404, "notFound", f"label {id}")
        if any(l["name"] == body.get("name") for l in self.s.labels if l is not found):
            raise http_error(409, "aborted", "Label name exists or conflicts")
        found.update(copy.deepcopy(body))
        return copy.deepcopy(found)

    def _create(self, body: dict, **_):
        name = body["name"]
        if name in self.s.label_names():
            raise http_error(409, "duplicate", f"Label exists: {name}")
        self.s.add_user_label(name, body.get("color"))
        self.s.labels[-1].update(copy.deepcopy(body))
        return copy.deepcopy(self.s.labels[-1])


class _GmailDrafts:
    def __init__(self, svc: FakeGmail):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "drafts.list", self._list, kw)

    def _list(self, maxResults: int = 100, pageToken: Optional[str] = None, **_):
        ids = sorted(self.s.drafts)
        start = int(pageToken or 0)
        page = ids[start: start + maxResults]
        out: dict[str, Any] = {"drafts": [
            {"id": i, "message": {"id": (self.s.drafts[i].get("message") or {}).get("id", i)}}
            for i in page]}
        if start + maxResults < len(ids):
            out["nextPageToken"] = str(start + maxResults)
        return out

    def get(self, **kw):
        return _Call(self.s, "drafts.get", self._get, kw)

    def _get(self, id: str, **_):
        if id not in self.s.drafts:
            raise http_error(404, "notFound", id)
        return copy.deepcopy(self.s.drafts[id])

    def create(self, **kw):
        return _Call(self.s, "drafts.create", self._create, kw)

    def _raw(self, body: dict, media_body) -> str:
        """Gmail writes the mailbox's own address into a draft's From, whatever was sent (verify_sample.compare_draft)."""
        raw = (body.get("message") or {}).get("raw")
        raw = base64.urlsafe_b64decode(raw) if raw is not None else media_body.read_all()
        raw = re.sub(rb"(?im)^From: [^\r\n]*", b"From: " + self.s.owner.encode(), raw, count=1)
        return base64.urlsafe_b64encode(raw).decode("ascii")

    def _create(self, body: dict, media_body=None, **_):
        did = self.s._new_id("draft")
        raw = self._raw(body, media_body)
        self.s.drafts[did] = {
            "id": did, "message": {"id": did, "raw": raw, "labelIds": ["DRAFT"]},
        }
        return {"id": did, "message": {"id": did}}

    def delete(self, **kw):
        return _Call(self.s, "drafts.delete", lambda id, **_: self.s.drafts.pop(id, None) and {}, kw)

    def update(self, **kw):
        return _Call(self.s, "drafts.update", self._update, kw)

    def _update(self, id: str, body: dict, media_body=None, **_):
        if id not in self.s.drafts:
            raise http_error(404, "notFound", id)
        raw = self._raw(body, media_body)
        mid = self.s._new_id("dmsg")
        self.s.drafts[id]["message"] = {"id": mid, "raw": raw, "labelIds": ["DRAFT"]}
        return {"id": id, "message": {"id": mid}}


class _GmailHistory:
    def __init__(self, svc: FakeGmail):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "history.list", self._list, kw)

    def _list(self, startHistoryId: str, maxResults: int = 100,
              pageToken: Optional[str] = None, **_):
        if int(startHistoryId) < self.s.history_floor:
            raise http_error(404, "notFound", "Requested entity was not found.")
        rows = [h for h in self.s.history if int(h["id"]) > int(startHistoryId)]
        start = int(pageToken or 0)
        out: dict[str, Any] = {"history": copy.deepcopy(rows[start: start + maxResults]),
                               "historyId": str(self.s._hist)}
        if start + maxResults < len(rows):
            out["nextPageToken"] = str(start + maxResults)
        return out


_MAILBOX_SETTINGS = {"Vacation": "vacation_settings", "Pop": "pop_settings", "Imap": "imap_settings",
                     "Language": "language_settings", "AutoForwarding": "auto_forwarding"}


class _GmailSettings:
    def __init__(self, svc: FakeGmail):
        self.s = svc

    def filters(self):
        return _GmailFilters(self.s)

    def sendAs(self):
        return _GmailSendAs(self.s)

    def __getattr__(self, name):
        """getVacation, updateVacation and the like: each reads or replaces one stored dict."""
        verb, what = name[:3], name[3:]
        if name.startswith("update"):
            verb, what = "update", name[6:]
        if verb not in ("get", "update") or what not in _MAILBOX_SETTINGS:
            raise AttributeError(name)

        def do(body: Optional[dict] = None, **_):
            if verb == "update":
                setattr(self.s, _MAILBOX_SETTINGS[what], copy.deepcopy(body))
            return copy.deepcopy(getattr(self.s, _MAILBOX_SETTINGS[what]))
        return lambda **kw: _Call(self.s, f"settings.{name}", do, kw)

    def forwardingAddresses(self):
        return _GmailForwardingAddresses(self.s)

    def delegates(self):
        return _GmailDelegates(self.s)


class _GmailForwardingAddresses:
    def __init__(self, svc: FakeGmail):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "forwardingAddresses.list",
                     lambda **_: {"forwardingAddresses": copy.deepcopy(self.s.forwarding_addresses)}, kw)

    def create(self, **kw):
        return _Call(self.s, "forwardingAddresses.create", self._create, kw)

    def _create(self, body: dict, **_):
        address = body["forwardingEmail"].lower()
        if any(x.get("forwardingEmail", "").lower() == address for x in self.s.forwarding_addresses):
            raise http_error(409, "alreadyExists", "Requested entity already exists")
        item = {"forwardingEmail": body["forwardingEmail"], "verificationStatus": "accepted"}
        self.s.forwarding_addresses.append(item)
        return copy.deepcopy(item)


class _GmailDelegates:
    def __init__(self, svc: FakeGmail):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "delegates.list",
                     lambda **_: {"delegates": copy.deepcopy(self.s.mailbox_delegates)}, kw)

    def create(self, **kw):
        return _Call(self.s, "delegates.create", self._create, kw)

    def _create(self, body: dict, **_):
        address = body["delegateEmail"].lower()
        if any(x.get("delegateEmail", "").lower() == address for x in self.s.mailbox_delegates):
            raise http_error(409, "alreadyExists", "Requested entity already exists")
        item = {"delegateEmail": body["delegateEmail"]}
        self.s.mailbox_delegates.append(item)
        return copy.deepcopy(item)

    def delete(self, **kw):
        return _Call(self.s, "delegates.delete", self._delete, kw)

    def _delete(self, delegateEmail: str, **_):
        left = [x for x in self.s.mailbox_delegates if x["delegateEmail"].lower() != delegateEmail.lower()]
        if len(left) == len(self.s.mailbox_delegates):
            raise http_error(404, "notFound", "Requested entity was not found.")
        self.s.mailbox_delegates = left
        return {}


class _GmailSendAs:
    def __init__(self, svc: FakeGmail):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "sendAs.list", self._list, kw)

    def _list(self, **_):
        return {"sendAs": copy.deepcopy(self.s.send_as)}

    def patch(self, **kw):
        return _Call(self.s, "sendAs.patch", self._patch, kw)

    def _patch(self, sendAsEmail: str, body: dict, **_):
        for e in self.s.send_as:
            if (e.get("sendAsEmail") or "").lower() == sendAsEmail.lower():
                e.update(body)
                return copy.deepcopy(e)
        raise http_error(404, "notFound", f"no send-as entry for {sendAsEmail}")


class _GmailFilters:
    def __init__(self, svc: FakeGmail):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "filters.list", self._list, kw)

    def _list(self, **_):
        return {"filter": copy.deepcopy(self.s.filters)}

    def create(self, **kw):
        return _Call(self.s, "filters.create", self._create, kw)

    def _create(self, body: dict, **_):
        fid = self.s._new_id("filt")
        f = dict(body)
        f["id"] = fid
        self.s.filters.append(f)
        return f

    def delete(self, **kw):
        return _Call(self.s, "filters.delete", self._delete, kw)

    def _delete(self, id: str, **_):
        left = [f for f in self.s.filters if f["id"] != id]
        if len(left) == len(self.s.filters):
            raise http_error(404, "notFound", "Requested entity was not found.")
        self.s.filters = left
        return {}


# ======================================================================
# CALENDAR
# ======================================================================
# How Google shows a calendar nobody has touched.
CALENDAR_LOOK = {"colorId": "14", "backgroundColor": "#9fe1e7", "foregroundColor": "#000000", "selected": True}


class FakeCalendar(FakeService):
    def __init__(self, owner: str, tenant: str):
        super().__init__(owner, tenant)
        # NB: named `store`, not `events` — an attribute called `events`
        # would shadow the events() builder method below.
        self.store: dict[str, dict] = {}
        # NB: `calendar_store`, not `calendars` -- an attribute named
        # `calendars` would shadow the calendars() builder method, the same
        # trap `store` avoids for events().
        self.calendar_store: dict[str, dict] = {}
        self.cal_events: dict[str, dict[str, dict]] = defaultdict(dict)
        self.acls: dict[str, list[dict]] = defaultdict(list)
        # calendarList: the primary entry's own settings, what was patched onto
        # entries, and the calendars this user follows but does not own.
        self.primary_entry = {"id": owner, "primary": True, "accessRole": "owner"}
        self.list_settings: dict[str, dict] = {}
        self.followed: dict[str, dict] = {}
        # Sync tokens, for the mirror: each write stamps the event with a rising
        # sequence; `sync_expired` makes the next token answer 410, as Google
        # does when a full sync is required.
        self._eseq = 0
        self._event_seq: dict[tuple[str, str], int] = {}
        self.sync_expired = False
        self.new_id_on_move = self.refuse_moves = False

    def _emark(self, cal: str, eid: str) -> None:
        self._eseq += 1
        self._event_seq[(cal, eid)] = self._eseq

    def _events_of(self, cal: str) -> dict:
        return self.store if cal == "primary" else self.cal_events[cal]

    def edit_event(self, eid: str, cal: str = "primary", **fields) -> None:
        ev = self._events_of(cal)[eid]
        ev.update(fields)
        ev["updated"] = fields.get("updated") or "2030-01-01T00:00:00Z"
        self._emark(cal, eid)

    def cancel_event(self, eid: str, cal: str = "primary", updated: Optional[str] = None) -> None:
        self._events_of(cal)[eid].update(status="cancelled", **({"updated": updated} if updated else {}))
        self._emark(cal, eid)

    def add_calendar(self, summary: str, cal_id: Optional[str] = None,
                     access_role: str = "owner", primary: bool = False) -> str:
        cid = cal_id or self._new_id("cal")
        self.calendar_store[cid] = {
            "id": cid, "summary": summary, "accessRole": access_role,
            "primary": primary, "timeZone": "UTC",
        }
        return cid

    def add_event_to(self, cal_id: str, summary: str, ical: str,
                     organizer: Optional[str] = None,
                     event_id: Optional[str] = None) -> str:
        """
        Seed an event into a *secondary* calendar.

        `event_id` exists because Google gives the same event resource the
        same id on every calendar it appears on -- measured on a live tenant,
        where one event carried id `_edim6bb1dhkm6p9d60mj0g3jc` on three of a
        user's calendars. A fake that always minted a fresh id per calendar
        could not express that, which is why the collision it causes in the
        ledger went unnoticed until a live count did not add up.
        """
        eid = event_id or self._new_id("sevt")
        self.cal_events[cal_id][eid] = {
            "id": eid, "iCalUID": ical, "summary": summary, "status": "confirmed",
            "updated": "2024-01-01T00:00:00Z",
            "start": {"dateTime": "2024-06-01T09:00:00Z"},
            "end": {"dateTime": "2024-06-01T10:00:00Z"},
            "organizer": {"email": organizer or self.owner},
        }
        self._emark(cal_id, eid)
        return eid

    def add_acl_rule(self, cal_id: str, scope_type: str, role: str,
                     value: Optional[str] = None) -> None:
        scope = {"type": scope_type}
        if value:
            scope["value"] = value
        self.acls[cal_id].append({"id": self._new_id("aclrule"),
                                 "scope": scope, "role": role})

    def calendarList(self):
        return _CalList(self)

    def calendars(self):
        return _Calendars(self)

    def acl(self):
        return _CalAcl(self)

    def add_event(self, summary: str, ical: Optional[str] = None,
                  organizer: Optional[str] = None,
                  attendees: Optional[list[dict]] = None,
                  recurrence: Optional[list[str]] = None,
                  recurring_event_id: Optional[str] = None,
                  original_start: Optional[str] = None,
                  status: str = "confirmed",
                  updated: str = "2024-01-01T00:00:00Z",
                  attachments: Optional[list[dict]] = None,
                  event_id: Optional[str] = None) -> str:
        eid = event_id or self._new_id("evt")
        ev = {
            "id": eid,
            "iCalUID": ical or f"{eid}@tenantA.com",
            "summary": summary,
            "status": status,
            "updated": updated,
            "created": "2023-01-01T00:00:00Z",
            "etag": '"abc"',
            "htmlLink": "https://calendar.google.com/x",
            "start": {"dateTime": "2024-06-01T09:00:00Z"},
            "end": {"dateTime": "2024-06-01T10:00:00Z"},
            "organizer": {"email": organizer or self.owner},
            "creator": {"email": organizer or self.owner},
            "reminders": {"useDefault": True},
        }
        if attendees:
            ev["attendees"] = attendees
        if recurrence:
            ev["recurrence"] = recurrence
        if recurring_event_id:
            ev["recurringEventId"] = recurring_event_id
            ev["originalStartTime"] = {"dateTime": original_start}
        if attachments:
            ev["attachments"] = attachments
        if not ical:
            ev["hangoutLink"] = "https://meet.google.com/abc-defg-hij"
            ev["conferenceData"] = {"conferenceId": "abc-defg-hij"}
        self.store[eid] = ev
        self._emark("primary", eid)
        return eid

    def events(self):
        return _CalEvents(self)


class _CalList:
    def __init__(self, svc: FakeCalendar):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "calendarList.list", self._list, kw)

    def _list(self, minAccessRole: str = "", **_):
        # Google lists the primary calendar too, as itself (primary: True).
        rows = [self._entry(c) for c in (self.s.primary_entry, *self.s.calendar_store.values())]
        if minAccessRole == "owner":
            rows = [c for c in rows if c.get("accessRole") == "owner"]
        return {"items": copy.deepcopy(rows)}

    # The per-user presentation of a calendar (colour, name override, hidden).
    def get(self, **kw):
        return _Call(self.s, "calendarList.get", self._get, kw)

    def _get(self, calendarId: str, **_):
        if calendarId in ("primary", self.s.owner):
            return copy.deepcopy(self._entry(self.s.primary_entry))
        return copy.deepcopy(self._entry(self.s.calendar_store.get(calendarId, {"id": calendarId})))

    def _entry(self, c: dict) -> dict:
        """As the person set its look; what is off is left out, as Google documents for `hidden`."""
        row = {**CALENDAR_LOOK, **c, **self.s.list_settings.get(c["id"], {})}
        return {k: v for k, v in row.items() if v or k not in ("summaryOverride", "hidden", "selected")}

    def patch(self, **kw):
        return _Call(self.s, "calendarList.patch", self._patch, kw)

    def _patch(self, calendarId: str, body: dict, **_):
        if calendarId == "primary":       # as Google answered every one, live
            raise http_error(400, "invalid", "Invalid resource id value.")
        self.s.list_settings.setdefault(calendarId, {}).update(body)
        return {"id": calendarId, **body}

    def insert(self, **kw):
        return _Call(self.s, "calendarList.insert", self._insert, kw)

    def _insert(self, body: dict, **_):
        if body["id"] in self.s.followed:
            raise http_error(409, "duplicate", "already in the calendar list")
        self.s.followed[body["id"]] = dict(body)
        return dict(body)


class _Calendars:
    def __init__(self, svc: FakeCalendar):
        self.s = svc

    def get(self, **kw):
        return _Call(self.s, "calendars.get", self._get, kw)

    def _get(self, calendarId: str, **_):
        if calendarId != "primary" and "@" not in calendarId and calendarId not in self.s.calendar_store:
            raise http_error(404, "notFound", calendarId)      # as Google answers for a deleted calendar
        return copy.deepcopy(self.s.calendar_store.get(calendarId, {"id": calendarId}))

    def insert(self, **kw):
        return _Call(self.s, "calendars.insert", self._insert, kw)

    def delete(self, **kw):
        return _Call(self.s, "calendars.delete", self._delete, kw)

    def _delete(self, calendarId: str, **_):
        self.s.calendar_store.pop(calendarId, None)
        self.s.cal_events.pop(calendarId, None)
        return {}

    def patch(self, **kw):
        return _Call(self.s, "calendars.patch", self._patch, kw)

    def _patch(self, calendarId: str, body: dict, **_):
        if calendarId not in self.s.calendar_store:
            raise http_error(404, "notFound", calendarId)
        self.s.calendar_store[calendarId].update(body)
        return copy.deepcopy(self.s.calendar_store[calendarId])

    def _insert(self, body: dict, **_):
        cid = self.s._new_id("cal")
        self.s.calendar_store[cid] = {
            "id": cid, "summary": body.get("summary"),
            "description": body.get("description"),
            "timeZone": body.get("timeZone", "UTC"),
            "accessRole": "owner", "primary": False,
        }
        return {"id": cid, "summary": body.get("summary")}


class _CalAcl:
    def __init__(self, svc: FakeCalendar):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "acl.list", self._list, kw)

    def _list(self, calendarId: str, **_):
        return {"items": [{"etag": f"{r.get('id')}-{r.get('role')}", **copy.deepcopy(r)} for r in self.s.acls.get(calendarId, [])]}

    def _rule(self, calendarId: str, ruleId: str) -> dict:
        for r in self.s.acls.get(calendarId, []):
            if r.get("id") == ruleId:
                return r
        raise http_error(404, "notFound", ruleId)

    def patch(self, **kw):
        return _Call(self.s, "acl.patch", self._patch, kw)

    def _patch(self, calendarId: str, ruleId: str, body: dict, sendNotifications=None, **_):
        if sendNotifications is not False:      # Google emails whoever is given more, unless told not to
            raise AssertionError("calendar acl.patch during migration must pass sendNotifications=False")
        rule = self._rule(calendarId, ruleId)
        rule.update(body)
        return copy.deepcopy(rule)

    def delete(self, **kw):
        return _Call(self.s, "acl.delete", self._delete, kw)

    def _delete(self, calendarId: str, ruleId: str, **_):
        self.s.acls[calendarId].remove(self._rule(calendarId, ruleId))
        return {}

    def insert(self, **kw):
        return _Call(self.s, "acl.insert", self._insert, kw)

    def _insert(self, calendarId: str, body: dict, sendNotifications=None, **_):
        value = (body.get("scope") or {}).get("value") or ""
        if value.endswith("@group.calendar.google.com"):
            raise http_error(400, "invalid", "Invalid scope value.")
        # Mirrors the engine's own guarantee: never notify on a migration.
        if sendNotifications not in (False, None):
            raise AssertionError(
                "calendar acl.insert during migration must pass "
                "sendNotifications=False"
            )
        rid = self.s._new_id("aclrule")
        entry = dict(body)
        entry["id"] = rid
        self.s.acls[calendarId].append(entry)
        return entry


class _CalEvents:
    def __init__(self, svc: FakeCalendar):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "events.list", self._list, kw)

    @staticmethod
    def _as_told(e: dict, details: bool = True) -> dict:
        """Of a cancelled day Google promises its name, its series and its original start; of any other cancelled event
        the name alone, unless `details` were asked for."""
        if e.get("status") == "cancelled" and (e.get("recurringEventId") or not details):
            e = {k: e[k] for k in ("id", "status", "recurringEventId", "originalStartTime") if k in e}
        return copy.deepcopy(e)

    def _list(self, calendarId: str = "primary", maxResults: int = 250,
              pageToken: Optional[str] = None, showDeleted: bool = False,
              updatedMin: Optional[str] = None, syncToken: Optional[str] = None, iCalUID: Optional[str] = None, **_):
        # `store` is the primary calendar; secondary calendars keep their own
        # event dicts, so existing single-calendar tests are unaffected.
        source = (self.s.store if calendarId == "primary"
                 else self.s.cal_events[calendarId])
        rows = [e for e in source.values() if not iCalUID or e.get("iCalUID") == iCalUID]
        if syncToken is not None:
            if self.s.sync_expired:
                raise http_error(410, "fullSyncRequired", "Sync token is no longer valid")
            rows = [e for e in rows
                    if self.s._event_seq.get((calendarId, e["id"]), 0) > int(syncToken)]
        elif not showDeleted and not updatedMin:      # as documented: a cancelled day of a series is listed all the same
            rows = [e for e in rows if e.get("status") != "cancelled" or e.get("recurringEventId")]
        if updatedMin:      # as documented: with the ones deleted since, whatever showDeleted says
            rows = [e for e in rows if (e.get("updated") or "") >= updatedMin]
        rows.sort(key=lambda e: e["id"], reverse=True)      # an order Google does not specify: a changed day before its series
        start = int(pageToken or 0)
        page = rows[start: start + maxResults]
        out: dict[str, Any] = {"items": [self._as_told(e, showDeleted) for e in page]}
        if start + maxResults < len(rows):
            out["nextPageToken"] = str(start + maxResults)
        else:
            out["nextSyncToken"] = str(self.s._eseq)
        return out

    def delete(self, **kw):
        return _Call(self.s, "events.delete", self._delete, kw)

    def _delete(self, eventId: str, calendarId: str = "primary", sendUpdates: str = "", **_):
        if sendUpdates != "none":
            raise AssertionError("events.delete must pass sendUpdates='none'")
        source = self.s._events_of(calendarId)
        if eventId not in source:
            raise http_error(404, "notFound", eventId)
        source[eventId]["status"] = "cancelled"
        self.s._emark(calendarId, eventId)
        return {}

    def get(self, **kw):
        return _Call(self.s, "events.get", self._get, kw)

    def _get(self, eventId: str, calendarId: str = "primary", **_):
        source = (self.s.store if calendarId == "primary" else self.s.cal_events[calendarId])
        if eventId not in source:
            raise http_error(404, "notFound", eventId)
        return self._as_told(source[eventId])

    # The whole point of Module 4b. If anyone swaps this for insert, every
    # attendee of every historical meeting gets an invitation. The one allowed
    # exception: an out-of-office / focus-time / working-location event, which
    # import cannot create, has no attendees, and is sent with no notification.
    def insert(self, **kw):
        body = kw.get("body") or {}
        if (kw.get("sendUpdates") != "none" or body.get("attendees")
                or body.get("eventType") not in ("outOfOffice", "focusTime",
                                                 "workingLocation")):
            raise AssertionError(
                "calendar events.insert must not be used for migration — "
                "it notifies attendees. Use events.import_."
            )
        return _Call(self.s, "events.insert", self._typed_insert, kw)

    def _typed_insert(self, body: dict, calendarId: str = "primary", **_):
        eid = self.s._new_id("typed")
        self.s.store[eid] = {**copy.deepcopy(body), "id": eid}
        return {"id": eid}

    def move(self, **kw):
        return _Call(self.s, "events.move", self._move, kw)

    def _move(self, calendarId: str, eventId: str, destination: str, sendUpdates: str = "", **_):
        """As documented: the event goes to the other calendar, which organises it from then on. Google does not say
        whether it keeps its id; `new_id_on_move` gives it another."""
        if sendUpdates != "none":
            raise AssertionError("events.move must pass sendUpdates='none': the guests are told otherwise")
        if destination == "primary":
            raise http_error(400, "invalid", "Invalid resource id value.")
        to = "primary" if destination == self.s.owner else destination
        event = self.s._events_of(calendarId).get(eventId)
        if not event or event.get("status") == "cancelled":
            raise http_error(404, "notFound", eventId)
        if (event.get("eventType") or "default") != "default" or self.s.refuse_moves:
            raise http_error(403, "forbidden", "Cannot change the organizer of this event.")
        now = self.s._new_id("moved") if self.s.new_id_on_move else eventId
        for i, e in list(self.s._events_of(calendarId).items()):
            if i == eventId or e.get("recurringEventId") == eventId:
                new = i.replace(eventId, now, 1)
                self.s._events_of(to)[new] = {**copy.deepcopy(e), "id": new, "organizer": {"email": destination},
                                              **({"recurringEventId": now} if e.get("recurringEventId") else {})}
                e["status"] = "cancelled"
                self.s._emark(calendarId, i)
                self.s._emark(to, new)
        return copy.deepcopy(self.s._events_of(to)[now])

    def import_(self, **kw):
        return _Call(self.s, "events.import", self._import, kw)

    def _import(self, body: dict, calendarId: str = "primary", supportsAttachments: bool = False, **_):
        if not supportsAttachments:      # Google ignores them without the flag
            body = {k: v for k, v in body.items() if k != "attachments"}
        if "iCalUID" not in body:
            raise http_error(400, "required", "iCalUID is required for import")
        if "organizer" not in body:
            raise http_error(400, "required", "organizer is required for import")
        if "start" not in body or "end" not in body:
            raise http_error(400, "required", "start and end are required")
        # As Google: an iCalUID the calendar already holds is that same event, written again -- which cancels a series'
        # changed days (c06, a. -> b., 7 Dec 2026).
        events = self.s._events_of(calendarId)
        eid = next((i for i, e in events.items() if e.get("iCalUID") == body["iCalUID"]
                    and not e.get("recurringEventId")), None) or self.s._new_id("imp")
        for e in events.values():
            if e.get("recurringEventId") == eid:
                e["status"] = "cancelled"
        events[eid] = {**copy.deepcopy(body), "id": eid}
        for a in events[eid].get("attendees") or []:
            if a.get("email") == calendarId:      # as Google marks the calendar itself among the guests
                a["self"] = True
        return {"id": eid, "iCalUID": body["iCalUID"]}

    def instances(self, **kw):
        return _Call(self.s, "events.instances", self._instances, kw)

    def _instances(self, calendarId: str, eventId: str, originalStart: Optional[str] = None,
                   showDeleted: bool = False, **_):  # required, as in Google's client
        events = self.s._events_of(calendarId)
        master = events.get(eventId)
        if not master:
            raise http_error(404, "notFound", eventId)
        inst_id = f"{eventId}_" + re.sub(r"[-:]|\.\d+", "", originalStart or "inst")      # as Google: series_20261208T041500Z
        if inst_id not in events:
            inst = copy.deepcopy(master)
            inst.pop("recurrence", None)      # as documented: left out of a single day
            inst["id"] = inst_id
            inst["recurringEventId"] = eventId
            inst["originalStartTime"] = {"dateTime": originalStart}
            events[inst_id] = inst
        inst = events[inst_id]
        if inst.get("status") == "cancelled" and not showDeleted:      # Google leaves cancelled instances out
            return {"items": []}
        return {"items": [copy.deepcopy(inst)]}

    def patch(self, **kw):
        return _Call(self.s, "events.patch", self._patch, kw)

    def _patch(self, eventId: str, body: dict, calendarId: str = "primary", sendUpdates: str = "", **_):
        events = self.s._events_of(calendarId)
        if eventId not in events:
            raise http_error(404, "notFound", eventId)
        if sendUpdates != "none":
            raise AssertionError(
                "events.patch during migration must pass sendUpdates='none'"
            )
        # An imported event is a private copy: a patched guest list answers 200 and changes nothing (live, 2 Oct 2026).
        events[eventId].update({k: v for k, v in body.items() if k != "attendees"})
        return copy.deepcopy(events[eventId])


# ======================================================================
# Media doubles
# ======================================================================
class FakeMediaUpload:
    """Stands in for MediaFileUpload. Reads the scratch file eagerly."""

    def __init__(self, path: str, mimetype: Optional[str] = None,
                 chunksize: int = -1, resumable: bool = False):
        self.path = path
        self.mimetype = mimetype
        self.resumable = resumable
        with open(path, "rb") as fh:
            self._data = fh.read()

    def read_all(self) -> bytes:
        return self._data

    def size(self) -> int:
        return len(self._data)


class FakeIoUpload:
    """Stands in for MediaIoBaseUpload (bytes already in memory)."""

    def __init__(self, fd, mimetype: Optional[str] = None, chunksize: int = -1, resumable: bool = False):
        self.mimetype, self.resumable = mimetype, resumable
        self._data = fd.read()

    def read_all(self) -> bytes:
        return self._data

    def size(self) -> int:
        return len(self._data)


class FakeDownloader:
    """Stands in for MediaIoBaseDownload: one chunk, straight to the handle."""

    def __init__(self, fh, request, chunksize: int = -1):
        self.fh, self.request = fh, request
        self._done = False

    def next_chunk(self, num_retries: int = 0):
        data = self.request.execute()
        self.fh.write(data)
        self._done = True
        return None, True


# ======================================================================
# Auth double
# ======================================================================
class FakeAuth:
    """
    Stands in for AuthManager. Hands out one fake service per
    (tenant, api, user) so tests can reach in and assert on target state.
    """

    def __init__(self, settings):
        self.settings = settings
        self._svcs: dict[tuple, FakeService] = {}
        self.delegation_failures: set[tuple[str, str]] = set()

    def _credentials(self, tenant: str, user: str):
        """What the real AuthManager hands the Gmail verification quota (verify_gmail_quota.for_mailbox):
        a delegated identity with a service-account email and the impersonated subject."""
        from types import SimpleNamespace
        return SimpleNamespace(service_account_email=f"fake-sa@{tenant}.test", _subject=user)

    def _get(self, tenant: str, api: str, user: str) -> FakeService:
        key = (tenant, api, user)
        if key not in self._svcs:
            cls = {"drive": FakeDrive, "gmail": FakeGmail,
                   "calendar": FakeCalendar, "chat": FakeChat,
                   "people": FakePeople, "tasks": FakeTasks}[api]
            self._svcs[key] = cls(user, tenant)
            if api == "drive":
                self._link_drive_peers()
        svc = self._svcs[key]
        if api == "drive" and svc.shared_drives and svc.viewer != user:      # the same Drive, seen by this person
            seen = object.__new__(type("FakeDrive", (type(svc),), {"viewer": user}))
            seen.__dict__ = svc.__dict__
            return seen
        return svc

    def _link_drive_peers(self) -> None:
        """
        Point every source Drive at a target Drive and vice versa, so the
        fake's server-side copy can cross the tenant boundary the way the
        real API does. Each source is paired with the target of the same
        local part (u3@a <-> u3@b) when there is one: with many users at once
        (smallbox_sim, 41 workers) a single shared link sent every copy into
        the last target made, whose staging drive had the same fake id, and
        read as thousands of duplicates (24 Dec 2026). One pair, or names that
        do not match, still link to the last target, as before.
        """
        drives = {k: v for k, v in list(self._svcs.items()) if k[1] == "drive"}
        sources = [v for k, v in drives.items() if k[0] == "source"]
        targets = [v for k, v in drives.items() if k[0] == "target"]
        local = lambda d: (d.owner or "").split("@")[0].lower()
        by_local = {local(t): t for t in targets}
        for s in sources:
            t = by_local.get(local(s)) or (targets[-1] if targets else None)
            if t is None:
                continue
            s.peer = t              # type: ignore[attr-defined]
            t.peer = s              # type: ignore[attr-defined]
            s.peers, t.peers = targets, sources

    # Explicit accessors mirroring AuthManager's shorthands.
    def source_drive(self, user: str, writable: bool = False) -> FakeDrive:
        # Guarded as AuthManager guards it, so every engine test runs with the
        # source Drive read-only (plus copy into staging).
        from auth import ReadOnlyDrive
        svc = self._get("source", "drive", user)
        return svc if writable else ReadOnlyDrive(svc)       # type: ignore[return-value]

    def target_drive(self, user: str) -> FakeDrive:
        return self._get("target", "drive", user)          # type: ignore[return-value]

    def source_gmail(self, user: str) -> FakeGmail:
        return self._get("source", "gmail", user)          # type: ignore[return-value]

    def target_gmail(self, user: str) -> FakeGmail:
        return self._get("target", "gmail", user)          # type: ignore[return-value]

    def source_calendar(self, user: str) -> FakeCalendar:
        return self._get("source", "calendar", user)       # type: ignore[return-value]

    def target_calendar(self, user: str) -> FakeCalendar:
        return self._get("target", "calendar", user)       # type: ignore[return-value]

    def source_chat(self, user: str) -> "FakeChat":
        return self._get("source", "chat", user)       # type: ignore[return-value]

    def target_chat(self, user: str) -> "FakeChat":
        return self._get("target", "chat", user)       # type: ignore[return-value]

    def source_people(self, user: str) -> "FakePeople":
        return self._get("source", "people", user)     # type: ignore[return-value]

    def target_people(self, user: str) -> "FakePeople":
        return self._get("target", "people", user)     # type: ignore[return-value]

    def source_tasks(self, user: str) -> "FakeTasks":
        return self._get("source", "tasks", user)      # type: ignore[return-value]

    def target_tasks(self, user: str) -> "FakeTasks":
        return self._get("target", "tasks", user)      # type: ignore[return-value]

    @property
    def gone_accounts(self) -> set:
        """Accounts and groups deleted in the old Workspace; every other address is still somebody's there."""
        return self.__dict__.setdefault("_gone_accounts", set())

    def source_directory(self):
        """Resolves the users/{id} -> email lookup chat_engine needs."""
        return _FakeDirectory(self)

    def api(self, tenant: str, name: str, user: str):
        if name in ("docs", "slides"):
            return _FakeNativeReader(self._get(tenant, "drive", user))
        return self._get(tenant, name, user)

    def directory(self, tenant: str, writable: bool = False, **_):
        """Directory profiles (the verifier's `directory` service). A user nobody set
        answers with a name made from their address, the same on both tenants."""
        return _FakeProfiles(self.profiles.setdefault(tenant, {}))

    @property
    def profiles(self) -> dict:
        return self.__dict__.setdefault("_profiles", {})

    def verify_delegation(self, tenant: str, user: str) -> tuple[bool, str]:
        if (tenant, user) in self.delegation_failures:
            return False, "unauthorized_client"
        return True, "ok"


# ======================================================================
# CHAT
# ======================================================================
class FakeChat(FakeService):
    """
    Chat differs from the other services in two ways the fake has to model:
    a space carries an `importMode` flag that must be cleared by
    completeImport, and a message is attributed to whoever posted it -- which
    is the whole reason the engine impersonates each original sender.
    """

    # Chat is a single shared service, not a per-user silo: every user in an
    # organisation sees the same spaces. Instances therefore share one backing
    # store per tenant, or a message posted by one impersonated user would be
    # invisible (and 404) to another -- which is exactly how the engine
    # replays a conversation as its several original senders.
    _SHARED: dict[str, dict] = {}

    def __init__(self, owner: str, tenant: str):
        super().__init__(owner, tenant)
        shared = FakeChat._SHARED.setdefault(tenant, {
            "spaces": {}, "messages": defaultdict(list), "directory": {},
            "members": defaultdict(list), "reactions": {},
        })
        self.space_store: dict[str, dict] = shared["spaces"]
        self.message_store: dict[str, list[dict]] = shared["messages"]
        self.directory: dict[str, str] = shared["directory"]
        self.member_store: dict[str, list[dict]] = shared["members"]
        self.reaction_store: dict[str, list[dict]] = shared["reactions"]

    @classmethod
    def reset_shared(cls) -> None:
        cls._SHARED.clear()

    # -- seeding --------------------------------------------------------
    def add_space(self, display_name: str, space_type: str = "SPACE",
                  name: Optional[str] = None,
                  members: Optional[list[str]] = None) -> str:
        sid = name or f"spaces/{self._new_id('sp')}"
        self.space_store[sid] = {"name": sid, "displayName": display_name,
                                 "spaceType": space_type, "importMode": False}
        for email in (members or []):
            uid = f"users/{abs(hash(email)) % 10**12}"
            self.directory[uid] = email
            self.member_store[sid].append(
                {"name": f"{sid}/members/{self._new_id('mem')}",
                 "member": {"name": uid, "type": "HUMAN"}})
        return sid

    def add_chat_message(self, space: str, text: str, sender_email: str,
                         create_time: str = "2024-01-01T00:00:00Z",
                         thread: Optional[str] = None,
                         reactions: Optional[list[tuple[str, str]]] = None) -> str:
        uid = f"users/{abs(hash(sender_email)) % 10**12}"
        self.directory[uid] = sender_email
        mid = f"{space}/messages/{self._new_id('msg')}"
        entry = {"name": mid, "text": text, "createTime": create_time,
                 "sender": {"name": uid, "type": "HUMAN"}}
        if thread:
            entry["thread"] = {"name": thread}
        for emoji, who in reactions or []:
            ruid = f"users/{abs(hash(who)) % 10**12}"
            self.directory[ruid] = who
            self.reaction_store.setdefault(mid, []).append(
                {"emoji": {"unicode": emoji}, "user": {"name": ruid}})
            entry["emojiReactionSummaries"] = [{"emoji": {"unicode": emoji}}]
        self.message_store[space].append(entry)
        return mid

    def spaces(self):
        return _ChatSpaces(self)


class _ChatSpaces:
    def __init__(self, svc: FakeChat):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "spaces.list", self._list, kw)

    def _list(self, **_):
        return {"spaces": [copy.deepcopy(v) for v in list(self.s.space_store.values())]}

    def create(self, **kw):
        return _Call(self.s, "spaces.create", self._create, kw)

    def _create(self, body: dict, **_):
        # As Google does: import mode takes SPACE and GROUP_CHAT, never a DM.
        if body.get("importMode") and body.get("spaceType") not in (None, "SPACE", "GROUP_CHAT"):
            raise http_error(400, "invalidArgument", "Specify a space type of SPACE or "
                             "GROUP_CHAT. Other space types aren't supported.")
        sid = f"spaces/{self.s._new_id('sp')}"
        self.s.space_store[sid] = {
            "name": sid, "displayName": body.get("displayName"),
            "spaceType": body.get("spaceType", "SPACE"),
            "importMode": bool(body.get("importMode")),
        }
        return {"name": sid, "importMode": bool(body.get("importMode"))}

    def get(self, **kw):
        return _Call(self.s, "spaces.get", self._get, kw)

    def _get(self, name: str, **_):
        if name not in self.s.space_store:
            raise http_error(404, "notFound", name)
        return copy.deepcopy(self.s.space_store[name])

    def completeImport(self, **kw):
        return _Call(self.s, "spaces.completeImport", self._complete, kw)

    def _complete(self, name: str, **_):
        sp = self.s.space_store.get(name)
        if not sp:
            raise http_error(404, "notFound", name)
        if not sp.get("importMode"):
            raise http_error(400, "failedPrecondition",
                            "space is not in import mode")
        sp["importMode"] = False
        return {"name": name}

    def delete(self, **kw):
        return _Call(self.s, "spaces.delete", self._delete, kw)

    def _delete(self, name: str, **_):
        self.s.space_store.pop(name, None)
        return {}

    def messages(self):
        return _ChatMessages(self.s)

    def members(self):
        return _ChatMembers(self.s)


class _ChatMembers:
    """
    Membership, modelled because `direct` mode depends on it being real: a
    user who is not in a space cannot post to it, so a fake that accepted
    every post regardless would show attribution working when live Chat would
    have refused it.
    """

    def __init__(self, svc: FakeChat):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "members.list", self._list, kw)

    def _list(self, parent: str, **_):
        return {"memberships": copy.deepcopy(self.s.member_store.get(parent, []))}

    def create(self, **kw):
        return _Call(self.s, "members.create", self._create, kw)

    def _create(self, parent: str, body: dict, **_):
        if parent not in self.s.space_store:
            raise http_error(404, "notFound", parent)
        member = (body.get("member") or {})
        email = (member.get("name") or "").split("/")[-1].lower()
        existing = {(m.get("member") or {}).get("name", "").split("/")[-1].lower()
                    for m in self.s.member_store.get(parent, [])}
        if email in existing:
            raise http_error(409, "ALREADY_EXISTS", f"{email} is already a member")
        uid = f"users/{email}"
        self.s.directory[uid] = email
        self.s.member_store[parent].append(
            {"name": f"{parent}/members/{self.s._new_id('mem')}",
             "member": {"name": uid, "type": member.get("type", "HUMAN")}})
        return {"name": f"{parent}/members/{email}"}


class _ChatMessages:
    def __init__(self, svc: FakeChat):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "messages.list", self._list, kw)

    def _list(self, parent: str, **_):
        return {"messages": copy.deepcopy(self.s.message_store.get(parent, []))}

    def create(self, **kw):
        return _Call(self.s, "chat.messages.create", self._create, kw)

    def _create(self, parent: str, body: dict, messageReplyOption: str = "", **_):
        if parent not in self.s.space_store:
            raise http_error(404, "notFound", parent)
        # Google documents createTime as writable only in an import-mode space;
        # anywhere else it is refused, as the real API refuses it.
        if "createTime" in body and not self.s.space_store[parent].get("importMode"):
            raise http_error(400, "invalidArgument",
                            "createTime is only settable in an import-mode space")
        mid = f"{parent}/messages/{self.s._new_id('m')}"
        thread = (body.get("thread") or {}).get("name")
        known = {(m.get("thread") or {}).get("name") for m in self.s.message_store[parent]}
        if thread and thread not in known:
            if messageReplyOption != "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD":
                raise http_error(404, "notFound", thread)
            thread = None
        entry = {"name": mid, "text": body.get("text"),
                 "createTime": body.get("createTime"),
                 "thread": {"name": thread or f"{parent}/threads/{self.s._new_id('t')}"},
                 # attributed to whoever is posting -- i.e. this service's owner
                 "sender": {"name": f"users/{self.s.owner}", "type": "HUMAN"}}
        self.s.message_store[parent].append(entry)
        return entry

    def reactions(self):
        return _ChatReactions(self.s)


class _ChatReactions:
    def __init__(self, svc: FakeChat):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "reactions.list", self._list, kw)

    def _list(self, parent: str, **_):
        return {"reactions": copy.deepcopy(self.s.reaction_store.get(parent, []))}

    def create(self, **kw):
        return _Call(self.s, "reactions.create", self._create, kw)

    def _create(self, parent: str, body: dict, **_):
        entry = {"emoji": body["emoji"], "user": {"name": f"users/{self.s.owner}"}}
        self.s.reaction_store.setdefault(parent, []).append(entry)
        return entry


class _FakeDirectory:
    """Directory API double: the users().get() chat_engine relies on, and whether an account or a group is still there."""

    def __init__(self, auth: "FakeAuth"):
        self.auth = auth

    def users(self):
        return self

    groups = users

    def get(self, userKey: str = "", groupKey: str = "", **kw):
        userKey = userKey or groupKey
        directory: dict[str, str] = {}
        for (tenant, api, _user), svc in self.auth._svcs.items():
            if api == "chat" and tenant == "source":
                directory.update(getattr(svc, "directory", {}))

        class _Req:
            def execute(self_inner, num_retries: int = 0):
                email = directory.get(f"users/{userKey}") or ("@" in userKey and userKey)
                if not email or userKey in self.auth.gone_accounts:
                    raise http_error(404, "notFound", userKey)
                return {"primaryEmail": email}

        return _Req()


class _FakeNativeReader:
    """Docs/Slides `get` for a fake Drive native: one text run holding its export text,
    so two copies with the same export read as the same structure."""

    def __init__(self, drive: "FakeDrive"):
        self.drive = drive

    def documents(self):
        return self

    def presentations(self):
        return self

    def get(self, documentId: str = "", presentationId: str = "", **_):
        fid = documentId or presentationId
        if fid not in self.drive.exports or self.drive.hidden(fid):
            raise http_error(404, "notFound", fid)
        text = self.drive.exports[fid].decode("utf-8", "replace")
        return _Done(lambda: {"body": {"content": [{"paragraph": {"elements": [{"textRun": {"content": text}}]}}]}})


class _Done:
    def __init__(self, fn):
        self.fn = fn

    def execute(self, num_retries: int = 0):
        return self.fn()


class _FakeProfiles:
    """users().get / patch for Directory profiles, keyed by address on one tenant."""

    def __init__(self, store: dict):
        self.store = store

    def users(self):
        return self

    def _profile(self, key: str) -> dict:
        return self.store.setdefault(key, {"primaryEmail": key, "name": {
            "givenName": key.split("@")[0].title(), "familyName": "User"}})

    def get(self, userKey: str = "", **_):
        return _Done(lambda: copy.deepcopy(self._profile(userKey)))

    def patch(self, userKey: str = "", body: dict | None = None, **_):
        def go():
            self._profile(userKey).update(copy.deepcopy(body or {}))
            return copy.deepcopy(self._profile(userKey))
        return _Done(go)


# ======================================================================
# People (contacts) and Tasks
# ======================================================================
class FakePeople(FakeService):
    """
    Contacts. Models the two rules the engine has to respect: a group must
    exist before a contact can be put in it, and createContact rejects a body
    with no writable fields.
    """

    def __init__(self, owner: str, tenant: str):
        super().__init__(owner, tenant)
        self.contacts: dict[str, dict] = {}
        self.groups: dict[str, dict] = {}
        self.group_members: dict[str, list[str]] = defaultdict(list)
        self.others: list[dict] = []
        self.directory: dict[str, str] = {}      # who works there, as this person sees it: {address: full name}
        # Sync tokens, for the mirror; an expired one answers 400 FAILED_PRECONDITION.
        self._pseq = 0
        self._contact_seq: dict[str, int] = {}
        self.sync_expired = False

    def _pmark(self, rid: str) -> None:
        self._pseq += 1
        self._contact_seq[rid] = self._pseq

    def edit_contact(self, rid: str, given: str, updated: str = "2030-01-01T00:00:00Z") -> None:
        c = self.contacts[rid]
        c["names"] = [{"givenName": given, "displayName": given}]
        c["metadata"] = {"sources": [{"type": "CONTACT", "updateTime": updated}]}
        self._pmark(rid)

    def remove_contact(self, rid: str) -> None:
        self.contacts.pop(rid, None)
        self._pmark(rid)

    def add_contact(self, given: str, email: Optional[str] = None,
                    groups: Optional[list[str]] = None, updated: str = "2024-01-01T00:00:00Z") -> str:
        rid = f"people/{self._new_id('c')}"
        self.contacts[rid] = {
            "resourceName": rid,
            "names": [{"givenName": given, "displayName": given}],
            "emailAddresses": [{"value": email}] if email else [],
            "memberships": [
                {"contactGroupMembership": {"contactGroupResourceName": g}}
                for g in (groups or [])],
            "metadata": {"sources": [{"type": "CONTACT", "updateTime": updated}]},
        }
        self._pmark(rid)
        return rid

    def add_group(self, name: str) -> str:
        rid = f"contactGroups/{self._new_id('g')}"
        self.groups[rid] = {"resourceName": rid, "name": name,
                            "groupType": "USER_CONTACT_GROUP"}
        return rid

    def people(self):
        return _PeoplePeople(self)

    def contactGroups(self):
        return _PeopleGroups(self)

    def add_other(self, name: str, email: Optional[str]) -> str:
        """An "Other contacts" entry: someone Gmail collected from mail."""
        rid = f"otherContacts/{self._new_id('o')}"
        self.others.append({"resourceName": rid, "names": [{"displayName": name}],
                            "emailAddresses": [{"value": email}] if email else []})
        return rid

    def otherContacts(self):
        svc = self

        class _Other:
            def list(self, **kw):
                return _Call(svc, "people.otherContacts.list",
                             lambda **_: {"otherContacts": copy.deepcopy(svc.others)}, kw)
        return _Other()


class _PeoplePeople:
    def __init__(self, svc):
        self.s = svc

    def connections(self):
        return self

    def list(self, **kw):
        return _Call(self.s, "people.connections.list", self._list, kw)

    def _list(self, syncToken: Optional[str] = None, requestSyncToken: bool = False, **_):
        out: dict[str, Any]
        if syncToken is not None:
            if self.s.sync_expired:
                raise http_error(400, "failedPrecondition", "Sync token is expired.")
            changed = [r for r, q in list(self.s._contact_seq.items()) if q > int(syncToken)]
            out = {"connections": [
                copy.deepcopy(self.s.contacts[r]) if r in self.s.contacts
                else {"resourceName": r, "metadata": {"deleted": True}}
                for r in changed]}
        else:
            out = {"connections": [copy.deepcopy(v) for v in list(self.s.contacts.values())]}
        if syncToken is not None or requestSyncToken:
            out["nextSyncToken"] = str(self.s._pseq)
        return out

    def get(self, **kw):
        return _Call(self.s, "people.get", self._get, kw)

    def _get(self, resourceName: str, **_):
        if resourceName not in self.s.contacts:
            raise http_error(404, "notFound", resourceName)
        return copy.deepcopy(self.s.contacts[resourceName])

    def listDirectoryPeople(self, **kw):
        return _Call(self.s, "people.listDirectoryPeople", self._directory, kw)

    def _directory(self, readMask: str, sources: list[str], pageSize: int = 100, pageToken: Optional[str] = None, **_):
        """A Workspace that keeps its directory from apps gives an empty list, without an error (measured 1 Jan 2027)."""
        rows, at = sorted(self.s.directory.items()), int(pageToken or 0)
        out: dict[str, Any] = {"people": [{"names": [{"displayName": name}], "emailAddresses": [
            {"value": f"alias-of-{who}"}, {"value": who, "metadata": {"primary": True}}]} for who, name in rows[at:at + pageSize]]}
        return {**out, **({"nextPageToken": str(at + pageSize)} if at + pageSize < len(rows) else {})}

    def getBatchGet(self, **kw):
        return _Call(self.s, "people.getBatchGet", self._batch_get, kw)

    def _batch_get(self, resourceNames: list[str], **_):
        if len(resourceNames) > 200:
            raise http_error(400, "invalidArgument", "too many resource names")
        responses = []
        for name in resourceNames:
            if name in self.s.contacts:
                responses.append({"person": copy.deepcopy(self.s.contacts[name])})
            else:
                responses.append({"requestedResourceName": name,
                                  "status": {"code": 5, "message": "not found"}})
        return {"responses": responses}

    def createContact(self, **kw):
        return _Call(self.s, "people.createContact", self._create, kw)

    def _create(self, body: dict, **_):
        if not body:
            raise http_error(400, "invalidArgument", "person has no fields")
        self._one_of_each(body)
        rid = f"people/{self.s._new_id('c')}"
        rec = dict(body)
        rec["resourceName"] = rid
        self.s.contacts[rid] = rec
        return rec

    def _one_of_each(self, body: dict) -> None:
        for field in ("biographies", "birthdays", "genders", "names"):      # as Google documents it for createContact
            if len(body.get(field) or []) > 1:
                raise http_error(400, "invalidArgument", f"person.{field} is a singleton for contact sources")

    def updateContactPhoto(self, **kw):
        return _Call(self.s, "people.updateContactPhoto", self._photo, kw)

    def _photo(self, resourceName: str, body: dict, **_):
        self.s.contacts[resourceName]["_photoBytes"] = body["photoBytes"]
        self.s.contacts[resourceName]["photos"] = [{"url": f"https://lh3.googleusercontent.com/{resourceName}",
                                                    "metadata": {"source": {"type": "CONTACT"}}}]
        return {"person": {"resourceName": resourceName}}

    def deleteContactPhoto(self, **kw):
        return _Call(self.s, "people.deleteContactPhoto", self._no_photo, kw)

    def _no_photo(self, resourceName: str, **_):
        if resourceName not in self.s.contacts:
            raise http_error(404, "notFound", resourceName)
        self.s.contacts[resourceName].pop("_photoBytes", None)
        self.s.contacts[resourceName].pop("photos", None)
        return {"person": {"resourceName": resourceName}}

    def updateContact(self, **kw):
        return _Call(self.s, "people.updateContact", self._update, kw)

    def _update(self, resourceName: str, body: dict, updatePersonFields: str = "", **_):
        if resourceName not in self.s.contacts:
            raise http_error(404, "notFound", resourceName)
        self._one_of_each(body)
        for field in updatePersonFields.split(","):      # every named field is replaced: one not in the body is emptied
            self.s.contacts[resourceName].pop(field, None)
        self.s.contacts[resourceName].update({k: v for k, v in body.items() if k != "etag"})
        return copy.deepcopy(self.s.contacts[resourceName])

    def batchDeleteContacts(self, **kw):
        return _Call(self.s, "people.batchDeleteContacts",
                     lambda body, **_: [self._delete(r) for r in body["resourceNames"]] and {}, kw)

    def deleteContact(self, **kw):
        return _Call(self.s, "people.deleteContact", self._delete, kw)

    def _delete(self, resourceName: str, **_):
        self.s.contacts.pop(resourceName, None)
        for members in self.s.group_members.values():
            if resourceName in members:
                members.remove(resourceName)
        return {}


class _PeopleGroups:
    def __init__(self, svc):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "contactGroups.list", self._list, kw)

    SYSTEM = ("contactGroups/myContacts", "contactGroups/starred")      # both accounts have them; members can be added

    def _list(self, **_):
        return {"contactGroups": [{"resourceName": g, "name": g.split("/")[1], "groupType": "SYSTEM_CONTACT_GROUP"}
                                  for g in self.SYSTEM] + [copy.deepcopy(v) for v in list(self.s.groups.values())]}

    def update(self, **kw):
        return _Call(self.s, "contactGroups.update", self._update, kw)

    def _update(self, resourceName: str, body: dict, **_):
        if resourceName not in self.s.groups:
            raise http_error(404, "notFound", resourceName)
        name = body["contactGroup"]["name"]
        if any(g["name"] == name for rn, g in self.s.groups.items() if rn != resourceName):
            raise http_error(409, reason="ALREADY_EXISTS", message="Contact group name already exists.")
        self.s.groups[resourceName]["name"] = name
        return copy.deepcopy(self.s.groups[resourceName])

    def create(self, **kw):
        return _Call(self.s, "contactGroups.create", self._create, kw)

    def _create(self, body: dict, **_):
        name = (body.get("contactGroup") or {}).get("name") or "unnamed"
        # People rejects a duplicate name with 409 ALREADY_EXISTS rather than
        # returning the existing group. The fake used to create a second one
        # happily, which is why nothing caught contacts_engine failing every
        # re-run of a group that was already on the target -- and why it
        # surfaced as live failures instead of a red test.
        for g in list(self.s.groups.values()):
            if (g.get("name") or "") == name:
                raise http_error(409, reason="ALREADY_EXISTS",
                                 message="Contact group name already exists.")
        rid = f"contactGroups/{self.s._new_id('g')}"
        self.s.groups[rid] = {"resourceName": rid, "name": name,
                              "groupType": "USER_CONTACT_GROUP"}
        return self.s.groups[rid]

    def members(self):
        return self

    def modify(self, **kw):
        return _Call(self.s, "contactGroups.members.modify", self._modify, kw)

    def _modify(self, resourceName: str, body: dict, **_):
        if resourceName not in self.s.groups and resourceName not in self.SYSTEM:
            raise http_error(404, "notFound", resourceName)
        add, remove = body.get("resourceNamesToAdd", []), body.get("resourceNamesToRemove", [])
        if len(add) + len(remove) > 1000:
            raise http_error(400, "invalidArgument", "more than 1000 resource names")
        members = self.s.group_members[resourceName]
        for rn in add:
            if rn in self.s.contacts and rn not in members:
                members.append(rn)
                self.s.contacts[rn].setdefault("memberships", []).append(
                    {"contactGroupMembership": {"contactGroupResourceName": resourceName}})
        for rn in remove:
            if rn in members:
                members.remove(rn)
                self.s.contacts[rn]["memberships"] = [
                    m for m in self.s.contacts[rn].get("memberships", [])
                    if m["contactGroupMembership"]["contactGroupResourceName"] != resourceName]
        return {"notFoundResourceNames": [rn for rn in add if rn not in self.s.contacts]}

    def delete(self, **kw):
        return _Call(self.s, "contactGroups.delete", self._delete, kw)

    def _delete(self, resourceName: str, **_):
        self.s.groups.pop(resourceName, None)
        return {}


class FakeTasks(FakeService):
    """Task lists and tasks, including the parent/child link that decides
    whether a checklist keeps its structure."""

    def __init__(self, owner: str, tenant: str):
        super().__init__(owner, tenant)
        self.lists: dict[str, dict] = {}
        self.main_list = False      # give_main_list(): as every real account has one
        self.children_follow = True      # whether tasks.move to another list takes the tasks under it along
        # Not `self.tasks`: that name belongs to the resource accessor
        # `tasks()`, exactly as it does on the real client.
        self.task_store: dict[str, list[dict]] = defaultdict(list)

    def add_list(self, title: str) -> str:
        lid = self._new_id("tl")
        self.lists[lid] = {"id": lid, "title": title}
        return lid

    def give_main_list(self, title: str = "My Tasks") -> str:
        """The list Google gives every account: always there, listed first, never deleted (read on six accounts of
        infinexcreation.com, 31 Dec 2026)."""
        assert not self.lists
        self.main_list = True
        return self.add_list(title)

    def add_task(self, list_id: str, title: str, parent: Optional[str] = None,
                 status: str = "needsAction", due: Optional[str] = None, updated: str = "2026-01-01T00:00:00.000Z") -> str:
        tid = self._new_id("tk")
        rec = {"id": tid, "title": title, "status": status, "updated": updated}      # Google says it of every task
        if parent:
            rec["parent"] = parent
        if due:
            rec["due"] = due
        self.task_store[list_id].append(rec)
        self._put(list_id, rec, last=True)
        return tid

    def _put(self, list_id: str, rec: dict, previous: Optional[str] = None, last: bool = False) -> None:
        """Its place among its siblings: after `previous`, or first ("No parameter indicates an insertion or a move to the
        first position in the sublist", Use Google Tasks Parameters). `position` says it, and only it does."""
        row = [t for t in self.in_order(list_id, rec.get("parent")) if t is not rec]
        ids = [t["id"] for t in row]
        if previous and previous not in ids:
            raise http_error(400, "invalidArgument", f"unknown previous {previous}")
        row.insert(len(row) if last else ids.index(previous) + 1 if previous else 0, rec)
        for i, t in enumerate(row):
            t["position"] = f"{i:020d}"

    def in_order(self, list_id: str, parent: Optional[str] = None) -> list[dict]:
        """What the person sees in this list, or under this task, from the top."""
        return sorted((t for t in self.task_store.get(list_id, []) if t.get("parent") == parent), key=lambda t: t.get("position") or "")

    def edit_task(self, list_id: str, task_id: str, updated: str = "2030-01-01T00:00:00Z",
                  **fields) -> None:
        for t in self.task_store[list_id]:
            if t["id"] == task_id:
                t.update(fields)
                t["updated"] = updated

    def delete_task(self, list_id: str, task_id: str,
                    updated: str = "2030-01-01T00:00:00Z") -> None:
        """Tasks keeps a deleted task, flagged, for a sync to see."""
        self.edit_task(list_id, task_id, updated=updated, deleted=True)

    def tasklists(self):
        return _TaskLists(self)

    def tasks(self):
        return _Tasks(self)


class _TaskLists:
    def __init__(self, svc):
        self.s = svc

    def list(self, **kw):
        return _Call(self.s, "tasklists.list", self._list, kw)

    def _list(self, maxResults: int = 100, pageToken: Optional[str] = None, **_):
        rows = list(self.s.lists.values())
        start = int(pageToken or 0)
        page = rows[start:start + maxResults]
        out: dict[str, Any] = {"items": [copy.deepcopy(v) for v in page]}
        if start + maxResults < len(rows):
            out["nextPageToken"] = str(start + maxResults)
        return out

    def get(self, **kw):
        return _Call(self.s, "tasklists.get", self._get, kw)

    def _get(self, tasklist: str, **_):
        if tasklist == "@default":
            if self.s.lists:
                return copy.deepcopy(next(iter(self.s.lists.values())))
            raise http_error(404, "notFound", tasklist)
        if tasklist not in self.s.lists:
            raise http_error(404, "notFound", tasklist)
        return copy.deepcopy(self.s.lists[tasklist])

    def insert(self, **kw):
        return _Call(self.s, "tasklists.insert", self._insert, kw)

    def _insert(self, body: dict, **_):
        lid = self.s._new_id("tl")
        self.s.lists[lid] = {"id": lid, "title": body.get("title", "")}
        return self.s.lists[lid]

    def patch(self, **kw):
        return _Call(self.s, "tasklists.patch", self._patch, kw)

    def _patch(self, tasklist: str, body: dict, **_):
        if tasklist not in self.s.lists:
            raise http_error(404, "notFound", tasklist)
        self.s.lists[tasklist].update(body)
        return copy.deepcopy(self.s.lists[tasklist])

    def delete(self, **kw):
        return _Call(self.s, "tasklists.delete", self._delete, kw)

    def _delete(self, tasklist: str, **_):
        if self.s.main_list and tasklist == next(iter(self.s.lists), None):
            raise http_error(400, "invalid", "the default task list cannot be deleted")
        self.s.lists.pop(tasklist, None)
        self.s.task_store.pop(tasklist, None)
        return {}


class _Tasks:
    """Every write moves the task's own time, also a mere move to another place, and never back."""

    def __init__(self, svc):
        self.s = svc

    @staticmethod
    def _now(rec: dict) -> str:
        return max(rec.get("updated") or "", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))

    def list(self, **kw):
        return _Call(self.s, "tasks.list", self._list, kw)

    def _list(self, tasklist: str, updatedMin: Optional[str] = None,
              showDeleted: bool = False, showAssigned: bool = False, **_):
        if tasklist not in self.s.lists:
            raise http_error(404, "notFound", tasklist)          # as the API does for a deleted list
        rows = self.s.task_store.get(tasklist, [])
        if not showDeleted:
            rows = [t for t in rows if not t.get("deleted")]
        if not showAssigned:
            rows = [t for t in rows if not t.get("assignmentInfo")]
        if updatedMin:
            rows = [t for t in rows if (t.get("updated") or "") >= updatedMin]
        return {"items": copy.deepcopy(rows)}

    def delete(self, **kw):
        return _Call(self.s, "tasks.delete", self._delete, kw)

    def _delete(self, tasklist: str, task: str, **_):
        self.s.task_store[tasklist] = [t for t in self.s.task_store.get(tasklist, []) if t["id"] != task]
        return {}

    def get(self, **kw):
        return _Call(self.s, "tasks.get", self._get, kw)

    def _get(self, tasklist: str, task: str, **_):
        found = self._patch(tasklist, task, {})
        return {**found, "etag": hashlib.sha256(repr(sorted(found.items())).encode()).hexdigest()[:12]}

    def patch(self, **kw):
        return _Call(self.s, "tasks.patch", self._patch, kw)

    def _patch(self, tasklist: str, task: str, body: dict, **_):
        for t in self.s.task_store.get(tasklist, []):
            if t["id"] == task:
                t.update({k: v for k, v in body.items() if v is not None}, **({"updated": self._now(t)} if body else {}))
                for k in [k for k, v in body.items() if v is None]:      # null clears a field
                    t.pop(k, None)
                return copy.deepcopy(t)
        raise http_error(404, "notFound", task)

    def move(self, **kw):
        return _Call(self.s, "tasks.move", self._move, kw)

    def _move(self, tasklist: str, task: str, parent: Optional[str] = None, previous: Optional[str] = None,
              destinationTasklist: Optional[str] = None, **_):
        store, to = self.s.task_store, destinationTasklist or tasklist
        rec = next((t for t in store.get(tasklist, []) if t["id"] == task), None)
        if rec is None or to not in self.s.lists:
            raise http_error(404, "notFound", task)
        if parent and not any(t["id"] == parent for t in store.get(to, [])):
            raise http_error(400, "invalidArgument", f"unknown parent {parent}")
        if to != tasklist:      # the tasks under it come along, or stay on their own: Google does not say
            for t in [rec, *([c for c in store[tasklist] if c.get("parent") == task] if self.s.children_follow else [])]:
                store[tasklist].remove(t)
                store[to].append(t)
        rec.pop("parent", None)
        rec["updated"] = self._now(rec)
        if parent:
            rec["parent"] = parent
        self.s._put(to, rec, previous)
        return copy.deepcopy(rec)

    def insert(self, **kw):
        return _Call(self.s, "tasks.insert", self._insert, kw)

    def _insert(self, tasklist: str, body: dict, parent: Optional[str] = None, previous: Optional[str] = None, **_):
        if tasklist not in self.s.lists:
            raise http_error(404, "notFound", tasklist)
        # Measured on the sandbox target (2026-10-23): Google accepts a task with an
        # empty title, or none, and reads it back as "" -- there is no rule to model.
        if parent is not None and not any(
                t["id"] == parent for t in self.s.task_store.get(tasklist, [])):
            # The real API rejects a parent that is not in this list, which is
            # what makes ordering load-bearing rather than cosmetic.
            raise http_error(400, "invalidArgument", f"unknown parent {parent}")
        tid = self.s._new_id("tk")
        rec = {**body, "id": tid, "updated": self._now({})}
        if parent:
            rec["parent"] = parent
        self.s._put(tasklist, rec, previous)
        self.s.task_store[tasklist].append(rec)
        return rec
