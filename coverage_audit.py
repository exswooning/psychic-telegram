"""
coverage_audit.py
=================
Which supported data types does this source tenant actually contain?

`scope.py` says what the engine *can* migrate. `inventory.py` says what is
*there*. Nothing joined them, so the interesting question -- "which code
paths will this migration never exercise?" -- had to be answered by eye,
against a 40-row matrix, and in practice was not answered at all.

That gap is not hypothetical. This tenant's own seed manifest records
`grants_external: 0` alongside `grants_rejected: ["external:PermanentAPIError"]`
-- the seeder tried to create external collaborator grants, Google refused,
and the run carried on. External ACLs are the single most failure-prone
thing the engine does (they 403 on `domainPolicy` in any tenant that forbids
external sharing), and they have never once been exercised here. A green
migration says nothing about them.

Four verdicts, and the fourth is the point
------------------------------------------
COVERED    supported, and the source has instances -- the path gets exercised
ABSENT     supported, and the source has none -- a green run proves nothing
N/A        NONE in the scope matrix; nothing to cover, nothing to worry about
UNPROBED   supported, and this module cannot count it yet

UNPROBED exists because the alternative is worse. A coverage tool that
quietly treats what it did not measure as fine is the same defect as a
benchmark judge that passes a run which migrated zero files: every check
succeeds, and the success means nothing. Unprobed items are printed, counted
separately, and never allowed to look like coverage.

    python3 coverage_audit.py                 # every mapped source user
    python3 coverage_audit.py --user alice@…  # one user
    python3 coverage_audit.py --json          # machine-readable

Read-only. Exits non-zero when a supported category has no instances, so the
web UI and CI both see a failure rather than a wall of green.
"""

from __future__ import annotations

import logging

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import inventory                                    # noqa: E402
import scope                                        # noqa: E402
from auth import AuthManager                        # noqa: E402
from config import Settings                         # noqa: E402
from db import MigrationDB                          # noqa: E402

COVERED, ABSENT, NA, UNPROBED = "COVERED", "ABSENT", "N/A", "UNPROBED"
UNSEEDABLE_V = "UNSEEDABLE"
CHAT_ROW = "Google Chat spaces and messages"      # off by default (operator, 2026-10-31): not migrated


# ======================================================================
# Probes
# ======================================================================
# Keyed by the exact `ScopeItem.item` string. Exact, because a near-miss
# would silently demote a real probe to UNPROBED and the report would look
# thinner rather than wrong -- tests/test_coverage_audit.py asserts every key
# here exists in the scope matrix, so a reworded scope row fails the suite
# instead of quietly losing its probe.
#
# Each probe takes the merged per-user totals and returns an int.
def _drive_kinds(t: dict, *names: str) -> int:
    kinds = t.get("drive", {}).get("kinds", {})
    return sum(kinds.get(n, 0) for n in names)


# ======================================================================
# Deep probes (fableplan2 P2.5): one read of each service's own fields per
# user, for the scope rows the inventory never counted. Each count is the
# number of source items that exercise the row; None = could not ask.
# ======================================================================
NATIVE_DOCS = ("application/vnd.google-apps.document", "application/vnd.google-apps.spreadsheet",
               "application/vnd.google-apps.presentation")
DRIVE_LINK = ("drive.google.com", "docs.google.com")
EXPORT_SAMPLE = 200          # natives export-checked, per user
COMMENT_SAMPLE = 25          # natives asked for comments, per user


def _pages(call, key: str, limit: int = 20000):
    token, n = None, 0
    while True:
        resp = call(token)
        for x in resp.get(key, []):
            n += 1
            yield x
            if n >= limit:
                return
        token = resp.get("nextPageToken")
        if not token:
            return


def _too_large_to_export(svc, files: list) -> int:
    """Natives Google refuses to export in the engine's own format (exportSizeLimitExceeded). No field says
    so: a Doc of 20 MB of images reads quotaBytesUsed 1, and its text/plain export succeeds (18 Nov 2026)."""
    from config import EXPORT_MIME_MAP
    n = 0
    for f in [f for f in files if f.get("mimeType") in NATIVE_DOCS][:EXPORT_SAMPLE]:
        try:
            svc.files().export(fileId=f["id"], mimeType=EXPORT_MIME_MAP[f["mimeType"]][0]).execute()
        except Exception as exc:      # noqa: BLE001 - only the size refusal counts
            n += "exportSizeLimitExceeded" in str(exc)
    return n


def _deep_drive(auth: AuthManager, user: str) -> dict:
    svc = auth.source_drive(user)
    files = list(_pages(lambda t: svc.files().list(
        q="'me' in owners and trashed=false", pageSize=1000, pageToken=t, spaces="drive",
        fields="nextPageToken,files(id,mimeType,description,starred,modifiedTime,quotaBytesUsed,parents,inheritedPermissionsDisabled,"
               "permissions(id,role,expirationTime))").execute(), "files"))
    perms = {f["id"]: {p["id"] for p in f.get("permissions") or [] if p.get("role") != "owner"} for f in files}
    out = {
        "named": sum(1 for f in files if f.get("description") or f.get("starred")),
        "modified": sum(1 for f in files if f.get("modifiedTime")),
        "owned": len(files),
        "native_big": _too_large_to_export(svc, files),
        "timed_shares": sum(1 for f in files for p in f.get("permissions") or [] if p.get("expirationTime")),
        "limited": sum(1 for f in files if f.get("inheritedPermissionsDisabled")),
        # A listing says of no grant whether it is inherited (permissions.list does): one the folder also holds came from it.
        "inherited": sum(1 for f in files if perms[f["id"]] & set().union(
            *(perms.get(p, set()) for p in f.get("parents") or []))),
    }
    q = " or ".join(f"fullText contains '{d}'" for d in DRIVE_LINK)
    out["drive_links_in_files"] = sum(1 for _ in _pages(lambda t: svc.files().list(
        q=f"'me' in owners and trashed=false and ({q})", pageSize=100, pageToken=t,
        fields="nextPageToken,files(id)").execute(), "files", limit=500))
    commented = 0
    for f in [f for f in files if f.get("mimeType") in NATIVE_DOCS][:COMMENT_SAMPLE]:
        if svc.comments().list(fileId=f["id"], pageSize=1, fields="comments(id)").execute().get("comments"):
            commented += 1
    out["commented"] = commented
    return out


def _gmail_count(svc, q: str, limit: int = 500) -> int:
    return sum(1 for _ in _pages(lambda t: svc.users().messages().list(
        userId="me", q=q, maxResults=500, pageToken=t, includeSpamTrash=True).execute(), "messages", limit=limit))


def _deep_gmail(auth: AuthManager, user: str) -> dict:
    svc = auth.source_gmail(user)
    prof = svc.users().getProfile(userId="me").execute()
    send_as = svc.users().settings().sendAs().list(userId="me").execute().get("sendAs", [])
    return {
        "messages": int(prof.get("messagesTotal") or 0),
        "threaded": max(0, int(prof.get("messagesTotal") or 0) - int(prof.get("threadsTotal") or 0)),
        "attachments": _gmail_count(svc, "has:attachment"),
        "unread": _gmail_count(svc, "is:unread"),
        "flagged": _gmail_count(svc, "is:starred OR is:important OR category:promotions OR category:social "
                                     "OR category:updates OR category:forums"),
        "drive_links_in_mail": _gmail_count(svc, " OR ".join(DRIVE_LINK)),
        "filters": len(svc.users().settings().filters().list(userId="me").execute().get("filter", [])),
        "signatures": sum(1 for s in send_as if (s.get("signature") or "").strip()),
    }


def _deep_calendar(auth: AuthManager, user: str) -> dict:
    svc = auth.source_calendar(user)
    events = list(_pages(lambda t: svc.events().list(
        calendarId="primary", singleEvents=False, maxResults=2500, pageToken=t, showDeleted=False).execute(), "items"))
    cals = svc.calendarList().list(maxResults=250).execute().get("items", [])
    acl = svc.acl().list(calendarId="primary").execute().get("items", [])
    me = user.lower()

    def n(pred) -> int:
        return sum(1 for e in events if pred(e))
    return {
        "ical": n(lambda e: e.get("iCalUID")),
        "organizer": n(lambda e: (e.get("organizer") or {}).get("email")),
        "recurring": n(lambda e: e.get("recurrence")),
        "moved_instances": n(lambda e: e.get("recurringEventId")),
        "rsvp": n(lambda e: any(a.get("responseStatus") for a in e.get("attendees") or [])),
        "timed": n(lambda e: e.get("start")),
        "styled": n(lambda e: (e.get("reminders") or {}).get("overrides") or e.get("visibility")
                    or e.get("transparency") or e.get("colorId")),
        "extended": n(lambda e: e.get("extendedProperties")),
        "drive_links": n(lambda e: any(d in (e.get("description") or "") for d in DRIVE_LINK)),
        "attachments": n(lambda e: e.get("attachments")),
        "meet": n(lambda e: e.get("conferenceData")),
        "ooo_focus": n(lambda e: e.get("eventType") in ("outOfOffice", "focusTime")),
        "rooms": n(lambda e: any(a.get("resource") for a in e.get("attendees") or [])),
        "subscribed": sum(1 for c in cals if c.get("accessRole") != "owner"),
        "acl": sum(1 for r in acl if r.get("role") != "owner" and (r.get("scope") or {}).get("type") != "default"
                   and (r.get("scope") or {}).get("value", "").lower() != me),
    }


DEEP = {"drive": _deep_drive, "gmail": _deep_gmail, "calendar": _deep_calendar}


def _deep(totals: dict, svc: str, key: str):
    d = totals.get("deep", {}).get(svc)
    return None if d is None else d.get(key)


def _d(svc: str, key: str):
    return lambda t: _deep(t, svc, key)


PROBES = {
    # -- drive: structure and content ---------------------------------
    "Folder hierarchy (full depth)":
        lambda t: _drive_kinds(t, "folders"),
    "Binary files (PDF, video, Office, images, archives)":
        lambda t: _drive_kinds(t, "binaries"),
    "Google Docs / Sheets / Slides / Drawings":
        lambda t: _drive_kinds(t, "documents", "spreadsheets",
                               "presentations", "drawings"),
    "Shortcuts":
        lambda t: _drive_kinds(t, "shortcuts"),
    "Google Forms, Sites, Jamboard, Maps, Fusion Tables":
        lambda t: _drive_kinds(t, "forms", "sites", "jamboards"),
    "Apps Script projects":
        lambda t: _drive_kinds(t, "apps_script"),

    # -- drive: sharing -----------------------------------------------
    # These are the ones worth having. Every ACL class the engine
    # translates differently gets counted separately, because "142 shared
    # files" hides the fact that none of them are shared the risky way.
    "Direct ACLs (reader / commenter / writer / organizer)":
        lambda t: t.get("drive", {}).get("shared_internal", 0),
    "Domain-wide ACLs":
        lambda t: t.get("drive", {}).get("shared_domain", 0),
    "'Anyone with the link' ACLs":
        lambda t: t.get("drive", {}).get("shared_with_anyone", 0),
    "External collaborator ACLs":
        lambda t: t.get("drive", {}).get("shared_externally", 0),

    # -- drive: separate passes ---------------------------------------
    "Shared Drives (Team Drives)":
        lambda t: t.get("shared_drives", 0),
    "Shared-with-me files owned OUTSIDE the org":
        lambda t: t.get("external_shared_with_me", 0),

    # -- gmail --------------------------------------------------------
    "All messages including Spam and Trash":
        lambda t: t.get("gmail", {}).get("messages", 0),
    "User labels, nesting and colours":
        lambda t: t.get("gmail", {}).get("labels", 0),
    "Drafts":
        lambda t: t.get("gmail", {}).get("drafts", 0),

    # -- calendar -----------------------------------------------------
    "Primary calendar events":
        lambda t: t.get("calendar", {}).get("events", 0),
    "Secondary calendars owned by the user":
        # calendarList includes the primary, so anything beyond the first
        # is a real secondary calendar.
        lambda t: max(0, t.get("calendar", {}).get("calendars", 0) - 1),

    # -- chat ---------------------------------------------------------
    "Google Chat spaces and messages":
        lambda t: t.get("chat", 0),

    # -- other --------------------------------------------------------
    "Google Contacts (personal)":
        lambda t: t.get("contacts", 0),
    "Google Tasks":
        lambda t: t.get("tasks", 0),

    # -- gmail settings (92b82a9) ---------------------------------------
    # Migrated since that commit but never counted here until now, so a
    # green migration could not tell you whether any of this ever existed
    # on the source -- exactly the gap this module exists to close.
    "Vacation responder":
        lambda t: t.get("vacation_responders"),
    "POP / IMAP settings":
        lambda t: _none_if_both_unmeasured(t, "pop_enabled", "imap_enabled"),
    "Delegates and forwarding addresses":
        lambda t: _none_if_both_unmeasured(t, "delegates", "forwarding_addresses"),

    # -- identity -------------------------------------------------------
    "Groups and group membership":
        lambda t: t.get("groups"),

    # -- deep probes (fableplan2 P2.5) -----------------------------------
    "File names, descriptions, starred flag":
        _d("drive", "named"),
    "modifiedTime on files and folders":
        _d("drive", "modified"),
    "Native Docs larger than 10 MB":
        _d("drive", "native_big"),
    "Comments, replies, suggestions":
        _d("drive", "commented"),
    "Timed shares (expirationTime)":
        _d("drive", "timed_shares"),
    "Drive links inside migrated mail":
        _d("gmail", "drive_links_in_mail"),
    "Drive links inside migrated Drive files":
        _d("drive", "drive_links_in_files"),
    "Inherited (folder-derived) permissions":
        _d("drive", "inherited"),
    "Folders only chosen people may open (limited access)":
        _d("drive", "limited"),
    "File ownership":
        _d("drive", "owned"),
    "All headers (Received chain, DKIM, Message-ID)":
        _d("gmail", "messages"),
    "Attachments and MIME structure":
        _d("gmail", "attachments"),
    "Original timestamps":
        _d("gmail", "messages"),
    "Read / unread state":
        _d("gmail", "unread"),
    "Starred, Important, and Category assignments":
        _d("gmail", "flagged"),
    "Conversation threading":
        _d("gmail", "threaded"),
    "Spam re-classification avoided":
        _d("gmail", "messages"),
    "Filters and rules":
        _d("gmail", "filters"),
    "Signatures":
        _d("gmail", "signatures"),
    "Original iCalUID":
        _d("calendar", "ical"),
    "Original organizer":
        _d("calendar", "organizer"),
    "Recurring series (RRULE)":
        _d("calendar", "recurring"),
    "Modified instances of a series":
        _d("calendar", "moved_instances"),
    "Attendees and their RSVP status":
        _d("calendar", "rsvp"),
    "Start/end times, time zones, all-day events":
        _d("calendar", "timed"),
    "Reminders, visibility, transparency, colour":
        _d("calendar", "styled"),
    "extendedProperties (third-party app metadata)":
        _d("calendar", "extended"),
    "Drive links in event descriptions":
        _d("calendar", "drive_links"),
    "Drive attachments on events":
        _d("calendar", "attachments"),
    "Subscribed / shared calendars":
        _d("calendar", "subscribed"),
    "Calendar sharing ACLs":
        _d("calendar", "acl"),
    "Room and equipment resources":
        _d("calendar", "rooms"),
    "Google Meet conference data":
        _d("calendar", "meet"),
    "Out-of-office / focus-time event types":
        _d("calendar", "ooo_focus"),
    "Identity mapping (source -> target address)":
        lambda t: t.get("identities"),
}

# Supported rows no API can seed on a fresh tenant, with the reason. Never a pass; reported apart.
UNSEEDABLE = {
    "Meet recordings": "needs a Google Meet call recorded by people; no API makes a recording",
    "Extra addresses (email aliases)": "given at a domain switch, which a seeded tenant never has (test_switch_addresses plays one)",
}


def _none_if_both_unmeasured(t: dict, *keys: str) -> int | None:
    """Two independently-fallible probes folded into one scope row.

    UNPROBED only when NEITHER answered -- one real zero (settings scope
    granted, feature just off) must not be masked by the other probe
    failing on an older client that lacks it.
    """
    if all(t.get(k) is None for k in keys):
        return None
    return sum(t.get(k) or 0 for k in keys)


# ======================================================================
# Extra live counts inventory.py does not already gather
# ======================================================================
def _shared_drive_ids(auth: AuthManager, settings: Settings, user: str) -> set[str]:
    """IDs of genuine source shared drives this user can see.

    Returns IDs, not a count, because a shared drive is a TENANT-level
    object: every member sees the same drive, so summing per-user counts
    reports 2 drives shared with 5 people as "10". The caller unions these
    across users instead. Per-user summing is right for My Drive files
    (each belongs to exactly one owner) and wrong for anything shared, and
    conflating the two is how a coverage report ends up quoting a number
    five times larger than the thing it is counting.

    Staging drives are excluded: server_side mode creates a
    `MIGRATION-STAGING-<user>` drive in the target and adds the *source*
    user as an organizer, so it comes back in that user's drives().list().
    One left behind by an interrupted run (teardown refuses to delete a
    non-empty staging drive) would otherwise report "Shared Drives:
    covered" for a tenant that has none -- claiming a path is exercised
    when what was found is the migrator's own litter.
    """
    prefix = (getattr(settings, "staging_drive_prefix", "") or "").lower()
    try:
        drives = auth.source_drive(user).drives().list(
            pageSize=100, fields="drives(id,name)").execute().get("drives", [])
    except Exception:      # noqa: BLE001 - absence is the answer, not an error
        return set()
    return {d["id"] for d in drives
            if d.get("id")
            and not (prefix and (d.get("name") or "").lower().startswith(prefix))}


def _count_external_shared_with_me(auth: AuthManager, settings: Settings,
                                   user: str) -> int:
    """Files shared INTO this user whose owners are all outside the org.

    The one number on this report that is a live data-loss risk rather than
    a coverage gap. Nobody inside the tenant owns these, so no user's
    migration carries them, and with MIGRATE_EXTERNAL_SHARES off they are
    silently dropped rather than deferred. A non-zero count here against a
    default config means data will be lost on cutover.
    """
    domain = (settings.source_domain or "").lower()
    n = 0
    try:
        svc = auth.source_drive(user)
        token = None
        while True:
            resp = svc.files().list(
                q="sharedWithMe = true and trashed = false", pageSize=200,
                pageToken=token, fields="nextPageToken,files(owners(emailAddress))",
                spaces="drive", supportsAllDrives=True).execute()
            for f in resp.get("files", []):
                owners = [o.get("emailAddress", "") for o in f.get("owners") or []]
                if owners and all(
                        (o.split("@")[-1].lower() != domain) for o in owners):
                    n += 1
            token = resp.get("nextPageToken")
            if not token:
                break
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return 0
    return n


def _count_contacts(auth: AuthManager, user: str) -> int | None:
    """None means "could not ask" -- which is UNPROBED, not zero.

    The People scope is off by default (migrate_contacts defaults False), so
    an auth failure here means the question was not asked. Reporting that as
    ABSENT would tell an operator to go seed contacts when the real fix is a
    scope grant.
    """
    try:
        svc = auth.source_people(user)
        resp = svc.people().connections().list(
            resourceName="people/me", pageSize=1,
            personFields="names").execute()
        return int(resp.get("totalItems", 0))
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return None


def _count_tasks(auth: AuthManager, user: str) -> int | None:
    try:
        svc = auth.source_tasks(user)
        lists = svc.tasklists().list(maxResults=100).execute().get("items", [])
        total = 0
        for tl in lists:
            items = svc.tasks().list(tasklist=tl["id"], maxResults=100,
                                     showCompleted=True, showHidden=True, showAssigned=True).execute().get("items", [])
            total += len(items)
        return total
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return None


# -- gmail settings (92b82a9 migrated these; nothing ever counted them) ----
# Each is independent: an older googleapiclient discovery doc missing one
# method (AttributeError) is exactly as "could not measure" as a scope that
# was never granted (HttpError) -- both mean UNPROBED, not zero.
def _count_vacation_enabled(auth: AuthManager, user: str) -> int | None:
    try:
        v = auth.source_gmail(user).users().settings().getVacation(
            userId="me").execute()
        return 1 if v.get("enableAutoReply") else 0
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return None


def _count_pop_enabled(auth: AuthManager, user: str) -> int | None:
    try:
        p = auth.source_gmail(user).users().settings().getPop(
            userId="me").execute()
        return 0 if p.get("accessWindow", "disabled") == "disabled" else 1
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return None


def _count_imap_enabled(auth: AuthManager, user: str) -> int | None:
    try:
        i = auth.source_gmail(user).users().settings().getImap(
            userId="me").execute()
        return 1 if i.get("enabled") else 0
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return None


def _count_delegates(auth: AuthManager, user: str) -> int | None:
    try:
        d = auth.source_gmail(user).users().settings().delegates().list(
            userId="me").execute()
        return len(d.get("delegates", []))
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return None


def _count_forwarding_addresses(auth: AuthManager, user: str) -> int | None:
    try:
        f = auth.source_gmail(user).users().settings() \
            .forwardingAddresses().list(userId="me").execute()
        return len(f.get("forwardingAddresses", []))
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return None


def _count_groups(auth: AuthManager) -> int | None:
    """Tenant-level, like shared drives: every member's directory sees the
    same groups, so this is one call, not a per-user sum."""
    try:
        groups = auth.source_directory().groups().list(
            domain=auth.settings.source_domain, maxResults=200
        ).execute().get("groups", [])
        return len(groups)
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return None


def collect(auth: AuthManager, settings: Settings, users: list[str]) -> dict:
    """Merge per-user counts into one tenant-wide total."""
    totals: dict = {
        "drive": {"kinds": {}, "shared_internal": 0, "shared_domain": 0,
                  "shared_externally": 0, "shared_with_anyone": 0},
        "gmail": {"messages": 0, "labels": 0, "drafts": 0},
        "calendar": {"calendars": 0, "events": 0},
        # A set while collecting, collapsed to a count at the end: shared
        # drives are tenant-level, so the union across users is the real
        # number and the per-user sum is a multiple of it.
        "_shared_drive_ids": set(),
        "shared_drives": 0,
        "external_shared_with_me": 0,
        "contacts": None,
        "tasks": None,
        # None until something actually counts it. Chat is only scanned when
        # MIGRATE_CHAT is on, and "off" means unmeasured, not empty.
        "chat": None,
        "vacation_responders": None,
        "pop_enabled": None,
        "imap_enabled": None,
        "delegates": None,
        "forwarding_addresses": None,
        "groups": None,
        "deep": {},
        "identities": None,
        "perUser": {},
        "errors": {},
        # Recorded so the report can tell "there are none" apart from "there
        # are some and we are configured to drop them".
        "migrate_external_shares": bool(
            getattr(settings, "migrate_external_shares", False)),
        "migrate_chat": bool(getattr(settings, "migrate_chat", False)),
    }

    for user in users:
        try:
            row = inventory.inventory_user(auth, settings, user)
        except Exception as exc:      # noqa: BLE001 - one dead account must
            # not blank the whole report; a missing source account is a real
            # and separate finding (this tenant has one).
            totals["errors"][user] = str(exc)[:120]
            continue

        d = row.get("drive", {})
        for k, v in d.get("kinds", {}).items():
            totals["drive"]["kinds"][k] = totals["drive"]["kinds"].get(k, 0) + v
        totals["drive"]["shared_externally"] += d.get("shared_externally", 0)
        totals["drive"]["shared_with_anyone"] += d.get("shared_with_anyone", 0)
        # inventory records per-file share classes but only totals two of
        # them, so the other two are recomputed from the file list here
        # rather than by re-walking Drive.
        for f in d.get("shared_files", []):
            if f.get("internal"):
                totals["drive"]["shared_internal"] += 1
            if f.get("domain"):
                totals["drive"]["shared_domain"] += 1

        for key in ("messages", "labels", "drafts"):
            totals["gmail"][key] += row.get("gmail", {}).get(key, 0)
        for key in ("calendars", "events"):
            totals["calendar"][key] += row.get("calendar", {}).get(key, 0)

        ch = row.get("chat")
        if ch and not ch.get("error"):
            totals["chat"] = ((totals["chat"] or 0)
                              + ch.get("spaces", 0) + ch.get("messages", 0))

        totals["_shared_drive_ids"] |= _shared_drive_ids(auth, settings, user)
        totals["external_shared_with_me"] += _count_external_shared_with_me(
            auth, settings, user)
        for key, fn in (
            ("contacts", _count_contacts), ("tasks", _count_tasks),
            ("vacation_responders", _count_vacation_enabled),
            ("pop_enabled", _count_pop_enabled),
            ("imap_enabled", _count_imap_enabled),
            ("delegates", _count_delegates),
            ("forwarding_addresses", _count_forwarding_addresses),
        ):
            n = fn(auth, user)
            if n is not None:
                totals[key] = (totals[key] or 0) + n

        for svc, fn in DEEP.items():
            try:
                got = fn(auth, user)
            except Exception as exc:      # noqa: BLE001 - this user's service is unmeasured, not empty
                totals["errors"].setdefault(f"{user} ({svc})", str(exc)[:120])
                continue
            acc = totals["deep"].setdefault(svc, {})
            for k, v in got.items():
                acc[k] = acc.get(k, 0) + v
        totals["perUser"][user] = row

    # Tenant-level, like shared drives -- every member's directory sees the
    # same groups, so one call rather than a per-user sum.
    totals["groups"] = _count_groups(auth)

    # Collapse the deduplicated set into the count the probes read. A set is
    # also not JSON-serialisable, so it must not survive into --json output.
    totals["shared_drives"] = len(totals.pop("_shared_drive_ids"))
    return totals


# ======================================================================
# Verdicts
# ======================================================================
def assess(totals: dict) -> list[dict]:
    rows = []
    for item in scope.filter_scope():
        if item.status == scope.NONE or (item.item == CHAT_ROW and not totals.get("migrate_chat", True)):
            verdict, count = NA, None
        elif item.item in UNSEEDABLE:
            verdict, count = UNSEEDABLE_V, None
        elif item.item not in PROBES:
            verdict, count = UNPROBED, None
        else:
            count = PROBES[item.item](totals)
            if count is None:
                verdict = UNPROBED
            else:
                verdict = COVERED if count > 0 else ABSENT
        rows.append({"service": item.service, "item": item.item,
                     "status": item.status, "verdict": verdict,
                     "count": count, "note": item.note})
    return rows


def render(rows: list[dict], totals: dict) -> str:
    order = {ABSENT: 0, UNPROBED: 1, COVERED: 2, NA: 3}
    absent = [r for r in rows if r["verdict"] == ABSENT]
    unprobed = [r for r in rows if r["verdict"] == UNPROBED]
    covered = [r for r in rows if r["verdict"] == COVERED]

    out = ["SOURCE COVERAGE — what a migration from this tenant would exercise", ""]
    out.append(f"  {len(covered)} covered · {len(absent)} absent · "
               f"{len(unprobed)} unprobed · "
               f"{sum(1 for r in rows if r['verdict'] == NA)} not migrated")
    out.append("")

    if absent:
        out.append("== ABSENT — supported, but this tenant has none ==========")
        out.append("   A migration will report success without ever running "
                   "these paths.")
        out.append("")
        for r in sorted(absent, key=lambda r: r["service"]):
            out.append(f"  [{r['service']:<8}] {r['item']}")
            if r["note"]:
                out.append(f"             {r['note'][:100]}")
        out.append("")

    if unprobed:
        out.append("== UNPROBED — not measured, so not evidence ==============")
        for r in sorted(unprobed, key=lambda r: r["service"]):
            out.append(f"  [{r['service']:<8}] {r['item']}")
        out.append("")

    unseedable = [r for r in rows if r["verdict"] == UNSEEDABLE_V]
    if unseedable:
        out.append("== UNSEEDABLE — supported, but no API can make one ======")
        for r in unseedable:
            out.append(f"  [{r['service']:<8}] {r['item']}: {UNSEEDABLE.get(r['item'], '')}")
        out.append("")

    out.append("== COVERED ===============================================")
    for r in sorted(covered, key=lambda r: (r["service"], -(r["count"] or 0))):
        out.append(f"  [{r['service']:<8}] {r['item'][:56]:<56} {r['count']:>7}")

    # Not a coverage gap -- a live data-loss risk, so it is called out
    # separately rather than sitting in a list of things to seed.
    ext = totals.get("external_shared_with_me") or 0
    if ext and not totals.get("migrate_external_shares"):
        out.append("")
        out.append("== DATA LOSS RISK =======================================")
        out.append(f"  {ext} file(s) are shared into these users by owners "
                   f"OUTSIDE the org.")
        out.append("  Nobody inside the tenant owns them, so no user's "
                   "migration carries them,")
        out.append("  and MIGRATE_EXTERNAL_SHARES is off -- they will be "
                   "dropped, not deferred.")
        out.append("  Set MIGRATE_EXTERNAL_SHARES=true to copy them into each "
                   "recipient's My Drive.")

    if totals.get("errors"):
        out.append("")
        out.append("== COULD NOT SCAN ========================================")
        for user, err in totals["errors"].items():
            out.append(f"  {user}: {err}")
        out.append("  A source account that cannot be read is not an empty "
                   "account -- its data is unmeasured, not absent.")

    _ = order
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[3])
    ap.add_argument("--account-id", type=int, default=None,
                    help="the Bitport account whose ledger and keys to use (default: the legacy one)")
    ap.add_argument("--user", action="append",
                    help="limit to specific source user(s)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--allow-absent", action="store_true",
                    help="report gaps but still exit 0")
    args = ap.parse_args(argv)

    settings = Settings(account_id=args.account_id)
    auth = AuthManager(settings)
    db = MigrationDB(settings.db_path)
    users = args.user or [r["source_email"] for r in db.all_identities()
                          if r["entity_type"] == "user"]
    if not users:
        print("no users in identity_map — run init-db first", file=sys.stderr)
        return 2

    totals = collect(auth, settings, users)
    totals["identities"] = sum(1 for r in db.all_identities()
                               if r["entity_type"] == "user" and r["source_email"] in users and dict(r).get("target_email"))
    rows = assess(totals)

    if args.json:
        print(json.dumps({"rows": rows, "totals": totals}, indent=2, default=str))
    else:
        print(render(rows, totals))

    absent = [r for r in rows if r["verdict"] == ABSENT]
    if absent and not args.allow_absent:
        print(f"\n{len(absent)} supported categor(ies) have no data on the "
              f"source. Seed them, or accept that this migration does not "
              f"test them.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
