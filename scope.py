"""
scope.py
========
The authoritative answer to "what, exactly, does this engine migrate?"

This module is deliberately data-first: the scope matrix below is a declarative
table, not prose buried in a README. It is rendered by the CLI (`main.py scope`)
and by the TUI's Scope screen, and it exports to Markdown for the change-approval
document that any real migration needs signed off before cutover.

Status values
-------------
FULL     Migrated with high fidelity. Losses, if any, are cosmetic.
PARTIAL  Migrated, but with a specific and named loss of fidelity. Every
         PARTIAL row is a conversation to have with stakeholders *before*
         cutover, not an incident to explain after it.
NONE     Not migrated by this engine. Either the API makes it impossible, or it
         needs a separate tool/pass. Named here so nobody discovers it on
         Monday morning.

The honest framing: a "100% migration" does not exist for Google Workspace
tenant-to-tenant. Commercial tools in this category (CloudM, BitTitan) carry
substantially the same NONE list. What distinguishes a good migration is that
the NONE list was agreed in advance.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, asdict
from typing import Iterable, Optional

from config import SOURCE_SCOPES, TARGET_SCOPES

FULL, PARTIAL, NONE = "FULL", "PARTIAL", "NONE"


@dataclass(frozen=True)
class ScopeItem:
    service: str      # drive | gmail | calendar | identity | other
    item: str         # human-readable data element
    status: str       # FULL | PARTIAL | NONE
    note: str         # why, and what the operator should do about it


# ======================================================================
# DRIVE
# ======================================================================
DRIVE_SCOPE = [
    ScopeItem("drive", "Folder hierarchy (full depth)", FULL,
              "Mirrored depth-first; cycle- and depth-guarded"),
    ScopeItem("drive", "Binary files (PDF, video, Office, images, archives)", FULL,
              "Byte-for-byte; source md5Checksum verified against target"),
    ScopeItem("drive", "File names, descriptions, starred flag", FULL,
              "A star, and the colour somebody gave a folder, are their own: what they put on a colleague's "
              "item or in a shared drive is set for them once that item is there and open to them. One on an "
              "outsider's file that stays with its owner is not"),
    ScopeItem("drive", "modifiedTime on files and folders", FULL,
              "Set explicitly so 'sort by modified' stays meaningful"),
    ScopeItem("drive", "Google Docs / Sheets / Slides / Drawings", PARTIAL,
              "download_upload mode round-trips these through OOXML: content "
              "and formatting survive, comments and revision history do not. "
              "TRANSFER_MODE=server_side copies them natively instead, with no "
              "round trip and no format degradation at all"),
    ScopeItem("drive", "Native Docs larger than 10 MB", PARTIAL,
              "files.export hard-fails at 10 MB, so download_upload logs "
              "SKIPPED_EXPORT_TOO_LARGE. TRANSFER_MODE=server_side never "
              "exports, so the ceiling does not apply and these migrate fully"),
    ScopeItem("drive", "Revision / version history", NONE,
              "No API to write revisions. Target files start at revision 1"),
    ScopeItem("drive", "Comments, replies, suggestions", PARTIAL,
              "On by default (MIGRATE_COMMENTS=false turns it off). The API cannot author a "
              "comment as someone else, so every migrated comment is written "
              "by the target user with the original author and date prefixed "
              "into the text. Suggestions (tracked changes) are not covered. "
              "A catch-up brings new and edited comments too, except where "
              "somebody outside can open the copy: Google decides whom it "
              "emails about a comment, so those are named for a person"),
    ScopeItem("drive", "Shortcuts", FULL,
              "Two-pass: deferred until the shortcut's target has migrated"),
    ScopeItem("drive", "Direct ACLs (reader / commenter / writer / organizer)", FULL,
              "Identity-translated via identity_map; applied with "
              "sendNotificationEmail=False"),
    ScopeItem("drive", "Timed shares (expirationTime)", FULL,
              "Carried onto the new grant. Drive only accepts an expiry on "
              "user/group grants between now and a year out; one outside that "
              "window is dropped with a warning rather than failing the grant. "
              "Where Google takes no end date at all, the share goes without "
              "one and the check names it"),
    ScopeItem("drive", "Drive links inside migrated mail", PARTIAL,
              "A Drive URL names a file by id, and files.copy mints a new one, "
              "so a copied link still points at the source file and dies with "
              "the source tenant. REWRITE_DRIVE_LINKS is ON by default and "
              "repoints them as the mail passes through. An email that comes "
              "before a file it names is replaced once that file has a copy; "
              "beside Google's import it is held back until then. Mail "
              "migrated BEFORE rewriting was "
              "switched on cannot be fixed in place (Gmail cannot edit a "
              "delivered message); REDO_UNREWRITTEN_LINKS replaces those "
              "copies instead, which is destructive and opt-in. Links held by "
              "external parties -- their mailbox, their bookmarks -- cannot be "
              "reached; external_shares.py reports who to tell"),
    ScopeItem("drive", "Drive links inside migrated Drive files", FULL,
              "A Doc whose text says 'the numbers are in <link to the Sheet>' "
              "names that Sheet by id, and files.copy mints a new one -- so "
              "the copied link points at the source file and dies with the "
              "source tenant, while resolving perfectly until then. "
              "drive_engine repoints them after the walk, once every id in "
              "the user's own tree is known (a link cannot be rewritten to a "
              "file that has not been copied yet). Verified end to end on a "
              "live 300-user tenant: 25 of 25 migrated documents named the "
              "TARGET file, none the source -- check_link_rewrite.py is that "
              "check, and it reads the migrated document's own body rather "
              "than trusting a counter"),
    ScopeItem("drive", "Domain-wide ACLs", FULL,
              "@tenantA.com rewritten to @tenantB.com; other domains pass through"),
    ScopeItem("drive", "'Anyone with the link' ACLs", FULL,
              "Preserved including allowFileDiscovery"),
    ScopeItem("drive", "External collaborator ACLs", PARTIAL,
              "Preserved verbatim, but fail if the target tenant's sharing "
              "policy forbids external sharing (403 domainPolicy)"),
    ScopeItem("drive", "ACLs for unmapped internal users", NONE,
              "Dropped and logged SKIPPED_UNMAPPED_IDENTITY. A high count "
              "usually means an incomplete identity_map, not a real change"),
    ScopeItem("drive", "Inherited (folder-derived) permissions", FULL,
              "Not given to each file again: the migrated folder lets the same people in. A copy that waits "
              "outside its colleague's folder has them as its own shares meanwhile"),
    ScopeItem("drive", "Folders only chosen people may open (limited access)", FULL,
              "The copy is closed before anybody is let in and anything goes in, and follows when the old one is closed or "
              "opened later. One Google would not close is not made, and nothing of it is left open. A single file that "
              "Google itself closed (nobody else can close one) lies in a closed folder \"Limited access\" beside its "
              "neighbours. A folder nobody Bitport works as may open is named (SKIPPED_LIMITED)"),
    ScopeItem("drive", "File ownership", PARTIAL,
              "The target user genuinely owns everything that lands, in both "
              "modes. What is NOT possible is transferring the *original* "
              "file object across tenants — Drive refuses to move a file "
              "between organisations in either direction (verified directly: "
              "403 insufficientFilePermissions), so target files are new "
              "objects with new IDs. Any link to the old file ID stays "
              "pointed at the source tenant. What somebody hands to a colleague in the old Workspace after it was migrated is "
              "followed: its one copy goes on and the new owner may edit it, or the new owner gets a copy of their own. Google "
              "would write to the new owner if Bitport made them the copy's owner, so that is a person's step; the client's "
              "report names each"),
    ScopeItem("drive", "Google Forms, Sites, Jamboard, Maps, Fusion Tables", PARTIAL,
              "No export representation, so download_upload logs "
              "SKIPPED_UNEXPORTABLE. TRANSFER_MODE=server_side copies them "
              "server-side instead, which does work — verified against live "
              "tenants for Forms. Linked response sheets and site publishing "
              "state still need checking by hand after cutover"),
    ScopeItem("drive", "Apps Script projects", PARTIAL,
              "Exported as JSON only. Container-bound scripts lose their binding"),
    ScopeItem("drive", "Shared Drives (Team Drives)", PARTIAL,
              "Files, folders, the drive's name, its members with their "
              "roles (people, groups, everyone in the domain) and who may "
              "open, download and share what is in it. A catch-up brings "
              "along what changed there since. NOT carried: the drive's "
              "colour and picture, and who hid it from their own list. A "
              "group with no group in the new Workspace is named "
              "(SKIPPED_NOT_A_USER), and so is a drive nobody can be read as"),
    ScopeItem("drive", "Shared-with-me files owned by a COLLEAGUE", NONE,
              "Skipped when OWNED_ONLY=true (default), and correctly so: the "
              "owner's own migration carries the file, and the recipient's "
              "access is restored by the ACL translation. Copying it here too "
              "would store one file once per recipient"),
    ScopeItem("drive", "Shared-with-me files owned OUTSIDE the org", PARTIAL,
              "These have no owner inside the source tenant, so no user's "
              "migration will ever carry them -- with MIGRATE_EXTERNAL_SHARES "
              "off (the default) they are silently lost, not deferred. Set it "
              "true to walk 'Shared with me' and copy items whose owners are "
              "all external; they land in the target user's My Drive root, "
              "since a shared-with-me file has no parent inside the user's "
              "own tree to mirror. Off by default because on most tenants it "
              "is a no-op that costs an extra listing per user -- confirm the "
              "count is zero rather than assuming it"),
    ScopeItem("drive", "Trashed items", NONE,
              "Excluded by the trashed=false query filter"),
    ScopeItem("drive", "DLP / copy-protected files", NONE,
              "Google gives them to nobody (capabilities.canDownload=false). Named on the migration page and in the "
              "client's report, and migrated by the next catch-up once their owner allows it (SKIPPED_NO_DOWNLOAD). "
              "So is what no API copies, with how its owner brings it over: Sites, My Maps, Google Earth projects "
              "(config.BY_HAND)"),
    ScopeItem("drive", "Drive labels", NONE,
              "Drive Labels API not implemented. Custom properties, the star, "
              "folder colour, creation date, 'viewers (or editors too) cannot download', "
              "'writers can share' and a file's lock ARE carried"),
    ScopeItem("drive", "Activity log / audit trail", NONE,
              "Source-tenant history is not transferable"),
]

# ======================================================================
# GMAIL
# ======================================================================
GMAIL_SCOPE = [
    ScopeItem("gmail", "Drive links, when DMS carries the mail", NONE,
              "DMS hands the whole mailbox to Google, so no message ever "
              "passes through this engine and REWRITE_DRIVE_LINKS has no code "
              "path to run in. Links in DMS-imported mail keep pointing at the "
              "source and die with it. Mail via the engine can rewrite them; "
              "that is the trade DMS asks for in exchange for not being rate "
              "limited by us"),
    ScopeItem("gmail", "All messages including Spam and Trash", FULL,
              "Raw RFC-822 blob copied untouched; narrow via GMAIL_QUERY if "
              "policy requires excluding Trash"),
    ScopeItem("gmail", "All headers (Received chain, DKIM, Message-ID)", FULL,
              "format='raw' means nothing is reconstructed"),
    ScopeItem("gmail", "Attachments and MIME structure", FULL,
              "Inside the raw blob; never re-encoded"),
    ScopeItem("gmail", "Original timestamps", FULL,
              "internalDateSource='dateHeader' — without this every message "
              "would appear to arrive on migration day"),
    ScopeItem("gmail", "Read / unread state", FULL,
              "Gmail models unread as the UNREAD label, so copying the label "
              "set carries state across. No message is spuriously marked unread"),
    ScopeItem("gmail", "Starred, Important, and Category assignments", FULL,
              "System labels share immutable IDs across all mailboxes"),
    ScopeItem("gmail", "User labels, nesting and colours", FULL,
              "Created parent-first so 'Clients/Acme/2024' resolves correctly; one "
              "the user hid stays hidden. A name, a colour or that choice changed "
              "later in the old mailbox follows"),
    ScopeItem("gmail", "Conversation threading", FULL,
              "Each message after a conversation's first is inserted into the "
              "target thread that first copy started (threadId), one "
              "conversation at a time, so the grouping is the source's. A "
              "thread gone from the target falls back to Gmail's own header "
              "grouping rather than losing the message"),
    ScopeItem("gmail", "Spam re-classification avoided", FULL,
              "messages.insert bypasses the delivery pipeline entirely — no "
              "spam scoring, no filters firing, no forwarding rules"),
    ScopeItem("gmail", "Drafts", FULL,
              "Migrated via users.drafts, same raw-copy approach as messages. "
              "Needs no scope beyond the baseline"),
    ScopeItem("gmail", "Google Chat history via Gmail", NONE,
              "Gmail rejects CHAT as a label on messages.insert (verified: "
              "400 Invalid label). Chat is migrated through the Chat API "
              "instead -- see the 'other' section"),
    ScopeItem("gmail", "Filters and rules", PARTIAL,
              "Criteria (from/to/subject/query) copied verbatim, not identity- "
              "mapped — a criteria string can combine conditions in ways that "
              "aren't safe to pattern-match and rewrite. Label add/remove "
              "actions are remapped the same way message labels are. One "
              "deleted or edited later in the old mailbox ends in the new one"),
    ScopeItem("gmail", "Signatures", PARTIAL,
              "On by default (MIGRATE_GMAIL_SETTINGS=false turns it off). Addresses inside the "
              "signature that have an identity_map entry are rewritten to their "
              "target equivalents, so a signature no longer advertises a "
              "mailbox on the tenant being decommissioned; addresses without a "
              "mapping are left verbatim rather than guessed at. Signatures on "
              "send-as aliases that do not exist on the target are logged "
              "SKIPPED_ALIAS_NOT_ON_TARGET"),
    ScopeItem("gmail", "Send-as aliases themselves", NONE,
              "Google requires the owner to confirm an alias by email before "
              "it can be used, which a migration cannot do on their behalf. "
              "Recreate aliases in the target tenant, then re-run with "
              "MIGRATE_GMAIL_SETTINGS=true to attach their signatures"),
    ScopeItem("gmail", "Vacation responder", FULL,
              "On by default (MIGRATE_GMAIL_SETTINGS=false turns it off), including its "
              "schedule. Off is the default on a new mailbox, so a "
              "responder that was never enabled copies nothing. One changed or "
              "switched off later follows"),
    ScopeItem("gmail", "Delegates and forwarding addresses", PARTIAL,
              "On by default (MIGRATE_GMAIL_SETTINGS=false turns it off). Delegate addresses "
              "go through the same identity map as signatures; one with no "
              "target mapping is dropped and counted rather than invented, and "
              "one taken off the old mailbox later is taken off the new one. "
              "Forwarding addresses are recreated but arrive UNVERIFIED by "
              "Google's own design — auto-forwarding to one only turns on "
              "target-side once the target confirms it, which a migration "
              "cannot do on the owner's behalf. Needs gmail.settings.sharing "
              "for delegates on the target; the source reads them, like every "
              "other setting, under gmail.readonly"),
    ScopeItem("gmail", "POP / IMAP settings", FULL,
              "Migrated verbatim when MIGRATE_GMAIL_SETTINGS=true"),
]

# ======================================================================
# CALENDAR
# ======================================================================
CALENDAR_SCOPE = [
    ScopeItem("calendar", "Primary calendar events", FULL,
              "events.import — never notifies attendees, unlike events.insert"),
    ScopeItem("calendar", "Original iCalUID", FULL,
              "Preserved, so the event stays the *same* event across systems "
              "and de-duplicates against attendees' existing copies"),
    ScopeItem("calendar", "Original organizer", FULL,
              "Preserved and identity-mapped rather than reassigned"),
    ScopeItem("calendar", "Recurring series (RRULE)", FULL,
              "Listed with singleEvents=false so the rule survives intact "
              "instead of expanding into thousands of standalone events"),
    ScopeItem("calendar", "Modified instances of a series", PARTIAL,
              "A day changed or cancelled on its own is found on the target "
              "series by its original start and patched with "
              "sendUpdates='none'. A day the user is invited to without the "
              "series arrives as an event of its own; one whose series failed "
              "is tried again with it. A changed day keeps the guests of its "
              "series"),
    ScopeItem("calendar", "Attendees and their RSVP status", FULL,
              "responseStatus preserved — nobody is re-asked to accept a "
              "meeting they already accepted"),
    ScopeItem("calendar", "Start/end times, time zones, all-day events", FULL, ""),
    ScopeItem("calendar", "Reminders, visibility, transparency, colour", FULL,
              "And what guests may do with an event, also when it is changed later"),
    ScopeItem("calendar", "extendedProperties (third-party app metadata)", FULL, ""),
    ScopeItem("calendar", "Drive links in event descriptions", PARTIAL,
              "Same rot as mail: 'agenda is in <drive link>' names a file that "
              "dies with the source tenant. Rewritten on copy under "
              "REWRITE_DRIVE_LINKS. Unlike mail an event can be edited, so "
              "the check names a link whose file came later and the repair "
              "after it corrects that link in place; "
              "repair_calendar_links.py does it for all of them at once. "
              "Links in chat messages are still NOT rewritten"),
    ScopeItem("calendar", "Drive attachments on events", PARTIAL,
              "Remapped through id_mapping. Dropped if the underlying file has "
              "not migrated — a dead link is worse than none. Migrate Drive first"),
    ScopeItem("calendar", "Secondary calendars owned by the user", FULL,
              "On by default (MIGRATE_SECONDARY_CALENDARS=false turns it off): each is "
              "recreated once, with its owner, and its events imported into it, in "
              "the colour, under the name and at the place in the list its owner gave it. "
              "A new name or description follows, and an event put on another "
              "calendar is moved there. Whoever else manages or follows a "
              "calendar follows its copy (see the next row)"),
    ScopeItem("calendar", "Subscribed / shared calendars", PARTIAL,
              "Re-followed at the end of every run with the same colour and "
              "name, also one the user manages for somebody else: a "
              "colleague's calendar through identity_map, a migrated "
              "secondary through its mapping, a public one as it is. Only "
              "where the owner's calendar is shared with the user on the "
              "target -- which MIGRATE_CALENDAR_ACLS carries"),
    ScopeItem("calendar", "Calendar sharing ACLs", PARTIAL,
              "On by default (MIGRATE_CALENDAR_ACLS=false turns it off), identity-mapped the "
              "same way Drive ACLs are and inserted with "
              "sendNotifications=false; whoever manages a calendar manages its "
              "copy, and a share changed or ended later follows. Unmapped "
              "internal users are dropped and logged rather than leaked. The source reads them under "
              "calendar.acls.readonly, so the source grant stays read-only"),
    ScopeItem("calendar", "Room and equipment resources", PARTIAL,
              "With MIGRATE_RESOURCES, rooms are recreated on the target -- "
              "their buildings and features first -- and mapped, so a meeting "
              "keeps its room. A room's address is minted per tenant, so it "
              "changes. The room's own calendar is not back-filled"),
    ScopeItem("calendar", "Google Meet conference data", PARTIAL,
              "A source Meet link dies with the source, so it is stripped on "
              "import. A meeting still ahead -- a series with no end, or one "
              "ending later -- gets a fresh Meet link on its organizer's "
              "copy. Past meetings keep none"),
    ScopeItem("calendar", "Out-of-office / focus-time event types", FULL,
              "Created as their own type (events.insert with their properties, "
              "no attendees, no notification) on the primary calendar, which "
              "import cannot do. One Google refuses is imported as an ordinary "
              "event rather than lost"),
    ScopeItem("calendar", "Working hours, appointment schedules", NONE,
              "Not exposed for write via the Calendar API"),
    ScopeItem("calendar", "Cancelled events", NONE, "Excluded by design"),
]

# ======================================================================
# IDENTITY / DIRECTORY
# ======================================================================
IDENTITY_SCOPE = [
    ScopeItem("identity", "Identity mapping (source -> target address)", FULL,
              "identity_map drives ACL, attendee and organizer translation"),
    ScopeItem("identity", "User account provisioning", NONE,
              "This engine MAPS identities, it does not CREATE them. Every "
              "target_email must already exist and be unsuspended before the "
              "run. Use GCDS, the Directory API, or your IdP"),
    ScopeItem("identity", "Passwords and 2FA enrolment", NONE,
              "Never transferable. Plan a credential-reset communication"),
    ScopeItem("identity", "Groups and group membership", PARTIAL,
              "groups_engine.py recreates groups on the target domain with "
              "their members and roles, each member identity-mapped; an "
              "unmapped member is skipped rather than invented. Group "
              "SETTINGS -- who can post, who reads the archive, moderation -- "
              "are not copied: they need the Groups Settings API, so the "
              "target's defaults apply, which are more restrictive rather "
              "than less. A catch-up brings a group or a member added since, "
              "and takes nobody out: who left a group is named on the list "
              "before a domain switch. Needs admin.directory.group granted on the target"),
    ScopeItem("identity", "Extra addresses (email aliases)", PARTIAL,
              "Only one Workspace can have a domain, so an address on it can only be given in the new one after the domain "
              "switch: then one click gives each to whoever had it (switch_addresses.py). Those on another domain are named, not given"),
    ScopeItem("identity", "Org units, admin roles, licences", NONE,
              "Directory provisioning concern, not a data-migration concern"),
]

# ======================================================================
# EVERYTHING ELSE
# ======================================================================
OTHER_SCOPE = [
    ScopeItem("other", "Google Contacts (personal)", PARTIAL,
              "On by default (MIGRATE_CONTACTS=false turns it off): names, emails, phones, "
              "organisations, addresses, birthdays and other dates, notes, URLs, chat "
              "names, relations, custom fields, labels and the star (both follow later), and each contact's own photo (not the drawn letter "
              "avatar). The auto-collected 'Other contacts' list cannot be "
              "written to at all — it refills on its own as mail is sent"),
    ScopeItem("other", "Directory contacts", NONE,
              "Not personal data; they come from the target tenant's own "
              "directory once accounts exist"),
    ScopeItem("other", "Google Tasks", PARTIAL,
              "On by default (MIGRATE_TASKS=false turns it off): lists, tasks in their order "
              "(a new order follows), notes, the Drive links in them, due dates, completion state and parent/child nesting. A task "
              "assigned from a Doc or Chat arrives as the user's own. `updated` is "
              "server-assigned, so every task shows today as last-modified — "
              "cosmetic, since the dates people read (due, completed) survive"),
    ScopeItem("other", "Google Keep", NONE, "Keep API is admin-export only"),
    ScopeItem("other", "Google Chat spaces and messages", PARTIAL,
              "Off by default (MIGRATE_CHAT=true, or naming chat for one run, turns it on). "
              "Named spaces are recreated in "
              "import mode and each message is replayed as its ORIGINAL "
              "sender, so a group conversation stays attributable rather than "
              "collapsing into one voice. In import mode each message keeps "
              "when it was written (createTime; if the tenant refuses it, the "
              "rest of that user's chat is stamped at migration time and the "
              "log says so), replies go back into their threads, reactions are "
              "added back by whoever reacted, and direct messages and group "
              "chats are created as themselves. A space every member sees is "
              "migrated once. Card/attachment-only messages are skipped. Needs "
              "the Chat service switched ON for both organisations plus a "
              "configured Chat app in each project"),
    ScopeItem("other", "Google Vault holds, exports, retention rules", NONE,
              "Legal-hold obligations need their own export path. Confirm with "
              "counsel before decommissioning the source tenant"),
    ScopeItem("other", "Google Groups archived conversations", NONE,
              "Groups Migration API not implemented"),
    ScopeItem("other", "Looker Studio, AppSheet, Marketplace app data", NONE,
              "Each vendor has its own transfer path"),
    ScopeItem("other", "Meet recordings", PARTIAL,
              "Only insofar as they live as ordinary video files in Drive, in "
              "which case they migrate as binaries"),
]

SCOPE_MATRIX: list[ScopeItem] = (
    DRIVE_SCOPE + GMAIL_SCOPE + CALENDAR_SCOPE + IDENTITY_SCOPE + OTHER_SCOPE
)

SERVICES = ["drive", "gmail", "calendar", "identity", "other"]


# ======================================================================
# Queries and renderers
# ======================================================================
def filter_scope(services: Optional[Iterable[str]] = None,
                 statuses: Optional[Iterable[str]] = None) -> list[ScopeItem]:
    svc = {s.lower() for s in services} if services else None
    sts = {s.upper() for s in statuses} if statuses else None
    return [
        i for i in SCOPE_MATRIX
        if (svc is None or i.service in svc) and (sts is None or i.status in sts)
    ]


def counts() -> dict[str, dict[str, int]]:
    """Per-service tally of FULL/PARTIAL/NONE."""
    out: dict[str, dict[str, int]] = {}
    for i in SCOPE_MATRIX:
        out.setdefault(i.service, {FULL: 0, PARTIAL: 0, NONE: 0})
        out[i.service][i.status] += 1
    return out


def oauth_scopes(settings=None) -> dict[str, list[str]]:
    """
    The OAuth scopes each tenant's service account must be granted.

    Pass a Settings to see what the *current configuration* actually needs --
    server_side transfer mode and the optional Gmail-settings pass each widen
    the grant. With no argument this reports the baseline.
    """
    if settings is None:
        return {"source": list(SOURCE_SCOPES), "target": list(TARGET_SCOPES)}
    from config import source_scopes, target_scopes
    return {"source": source_scopes(settings), "target": target_scopes(settings)}


def as_text(services: Optional[Iterable[str]] = None,
            statuses: Optional[Iterable[str]] = None,
            width: int = 100) -> list[str]:
    """Render the matrix as plain lines (shared by CLI and TUI)."""
    marks = {FULL: "[+]", PARTIAL: "[~]", NONE: "[-]"}
    lines: list[str] = []
    items = filter_scope(services, statuses)
    note_width = max(30, width - 56)

    for svc in SERVICES:
        rows = [i for i in items if i.service == svc]
        if not rows:
            continue
        lines.append("")
        lines.append(f"== {svc.upper()} " + "=" * max(0, width - len(svc) - 4))
        for r in rows:
            lines.append(f" {marks[r.status]} {r.item[:48]:<48} {r.status:<8}")
            if r.note:
                # Wrap the note under the item.
                words, cur = r.note.split(), ""
                for w in words:
                    if len(cur) + len(w) + 1 > note_width:
                        lines.append(f"       {cur}")
                        cur = w
                    else:
                        cur = f"{cur} {w}".strip()
                if cur:
                    lines.append(f"       {cur}")
    return lines


def as_markdown() -> str:
    """Export for the change-approval document."""
    marks = {FULL: "Full", PARTIAL: "Partial", NONE: "Not migrated"}
    out = ["# Migration Scope\n",
           "Legend: **Full** = high fidelity · **Partial** = named fidelity "
           "loss · **Not migrated** = out of scope for this engine.\n"]
    tally = counts()
    out.append("| Service | Full | Partial | Not migrated |")
    out.append("|---|---:|---:|---:|")
    for svc in SERVICES:
        t = tally.get(svc, {})
        out.append(f"| {svc} | {t.get(FULL,0)} | {t.get(PARTIAL,0)} "
                   f"| {t.get(NONE,0)} |")
    for svc in SERVICES:
        rows = [i for i in SCOPE_MATRIX if i.service == svc]
        if not rows:
            continue
        out.append(f"\n## {svc.title()}\n")
        out.append("| Data element | Status | Notes |")
        out.append("|---|---|---|")
        for r in rows:
            out.append(f"| {r.item} | {marks[r.status]} | {r.note} |")

    out.append("\n## OAuth scopes required\n")
    for tenant, scopes in oauth_scopes().items():
        out.append(f"\n**{tenant.title()} tenant service account:**\n")
        out.append("```")
        out.append(",\n".join(scopes))
        out.append("```")
    return "\n".join(out)


def as_json() -> str:
    return json.dumps(
        {
            "scope": [asdict(i) for i in SCOPE_MATRIX],
            "counts": counts(),
            "oauth_scopes": oauth_scopes(),
        },
        indent=2,
    )


def planned_volume(db, source_users: Optional[list[str]] = None) -> dict:
    """
    Concrete per-tenant volume from the latest discovery rows — the "how much"
    that complements the "what" above. Returns zeros if discovery has not run.
    """
    rows = db.conn.execute(
        """SELECT d.* FROM discovery d
           JOIN (SELECT source_user, MAX(scanned_at) ts FROM discovery
                 GROUP BY source_user) m
             ON d.source_user = m.source_user AND d.scanned_at = m.ts"""
    ).fetchall()
    if source_users:
        want = {u.lower() for u in source_users}
        rows = [r for r in rows if r["source_user"] in want]

    agg = {"users": len(rows), "files": 0, "folders": 0, "native": 0,
           "bytes": 0, "messages": 0, "max_depth": 0}
    for r in rows:
        agg["files"] += r["file_count"]
        agg["folders"] += r["folder_count"]
        agg["native"] += r["native_count"]
        agg["bytes"] += r["total_bytes"]
        agg["max_depth"] = max(agg["max_depth"], r["max_depth"])
        try:
            agg["messages"] += r["messages_total"] or 0
        except (IndexError, KeyError):
            pass
    return agg
