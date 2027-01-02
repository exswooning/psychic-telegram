"""
config.py
=========
Central tunables, MIME constants, and the OAuth scope lists for both tenants.

Everything here is either a plain constant or read from the environment so
that `README.md` section 1.2's `export FOO=bar` lines are the single source of
truth for how a run is configured — nothing else in the engine hardcodes a
domain, a key path, or a scope string.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field

# ======================================================================
# MIME constants
# ======================================================================
TRANSFER_MODES = ("download_upload", "server_side", "link_flip", "move", "adaptive")
# The modes that go through a staging shared drive on the target. `move` moves the
# file itself there (it leaves the source: no copy, no 750 GB a day, the same id,
# revisions and comments), which needs the source admin's "Distributing content
# outside" setting to let it -- drive_engine.move_preflight checks before a run.
STAGING_MODES = ("server_side", "link_flip", "move")
# A file whose move has begun: written before it leaves the source, so a run that
# stops between the two hops is finished by the next one (DriveMigrator.
# _resume_moves) -- the walk can no longer find a file that left the source.
MOVE_PENDING = "MOVE_PENDING"
# A moved file move_back.py put back where it was on the source: no longer migrated.
MOVED_BACK = "MOVED_BACK"
# An item copied to its owner's root because its source folder is a colleague's; placed by
# repair.place_unreached once that folder is on the target.
PLACE_PENDING = "PLACE_PENDING"
# What somebody handed to a colleague in the old Workspace after it was migrated as theirs (lesson 295). On the new owner's
# record: the copy made for that colleague goes on, and is the only one. On the first owner's: the new one has a copy of
# their own, which is the current one, and this one stays as it was that day.
WITH_A_COLLEAGUE = "SKIPPED_WITH_A_COLLEAGUE"
HANDED_OVER = "SKIPPED_HANDED_OVER"
# On the record of a service as a whole: the person's account in the old Workspace does not have it (lesson 316).
NO_SERVICE = "SKIPPED_NO_SERVICE"

# How a Chat space gets built on the target.
#
#   import   the space is created with importMode=True, filled, then released
#            with completeImport. Members never see a half-built space, and
#            no notification fires for a three-year-old message. Needs the
#            chat.import scope.
#   direct   an ordinary space, created and posted into live. Works without
#            chat.import, which is the point -- but members are added before
#            the backfill, so every replayed message notifies them. Fine for
#            a handful of spaces, unkind across a tenant.
CHAT_SPACE_MODES = ("import", "direct")

FOLDER_MIME = "application/vnd.google-apps.folder"

# The audit status of a message the engine did NOT insert because it carries no
# Drive link and was left for the DMS pass (split mode). It is DEFERRED work, not
# a decision: until the DMS delivers it the target is missing that mail. It
# starts with "SKIPPED" only because the engine skips it, so anything that reads
# SKIPPED% as "deliberately declined" -- the tally's expected count, the report's
# skipped total, the migrations page -- must treat this one apart, or a split
# run that never reached the DMS reports mail parity as perfect.
DEFERRED_TO_DMS = "SKIPPED_NO_DRIVE_LINK"
# Link mail the engine can never deliver rewritten -- a Message-ID the target already holds more than once,
# or a link to a file with no copy on the target. The operator's choice (8 Nov 2026): the DMS carries it like
# the rest, links unrewritten, rather than the engine. Owed to the DMS, not a failure that blocks it.
DMS_OWED_FAILURES = ("Ambiguous destination Message-ID", "Unresolved Drive link mapping")

# These reasons are saved on FAILED message rows. A generic retry must leave
# them to the recovery path that requires a unique, matching destination copy.
GMAIL_RECOVERY_AMBIGUOUS = "Ambiguous unclaimed destination Message-ID; recovery blocked"
GMAIL_RECOVERY_DIFFERENT = "Existing destination Message-ID has different content; manual review required"


def owed_to_dms(item_type: str, error: str) -> bool:
    return item_type in ("message", "draft") and any(m in (error or "") for m in DMS_OWED_FAILURES)
# Deferred mail becomes delivered only after fresh destination content/label
# checks with an exact mapped receipt. DMS completion counters alone never
# establish per-item delivery.
DELIVERED_BY_DMS = "DELIVERED_BY_DMS"
# A share with a colleague whose TARGET account does not exist yet -- not in this
# batch of users, or deleted. Owed, not declined: repair.reapply_owed_grants grants
# it once the account exists, and it deliberately does not start with SKIPPED, so
# the one-to-one check counts it missing until then.
OWED_GRANT = "OWED_GRANTEE_NO_ACCOUNT"
# A file bigger than one account's whole 750 GB a day. Each run copies it server-side
# (never streamed: that needs its size in disk here) as an account that has copied
# nothing yet that day, which it then spends. Refused, or with nobody fresh, it is
# left as this and listed for a person (api_server.UNCOPYABLE). Owed, not declined:
# not SKIPPED, so the one-to-one check counts it missing until it moves.
OVER_DAILY_CAP = "OVER_DAILY_CAP"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"

# What only a person can move, because Google hands it to nobody: {type: (short name, what people call it, one of it, what to
# do)}. The only such list: a Google Earth project was on none of the five there used to be, and 18 of dharan.gov.np's stayed
# behind with a count and no name (lesson 270).
BY_HAND: dict[str, tuple[str, str, str, str]] = {
    "application/vnd.google-apps.site": ("site", "Google Sites", "a Google Site",
        "its owner rebuilds it in the new account, or shares it with the new account and uses Duplicate site there"),
    "application/vnd.google-apps.map": ("map", "My Maps", "a My Map",
        "its owner exports it to KML in the old account and imports that file into a new map in the new one"),
    "application/vnd.google-apps.earth": ("earth", "Google Earth projects", "a Google Earth project",
        "its owner exports it as a KML file on Google Earth's home screen in the old account and imports that file in the new one"),
    "application/vnd.google-apps.jam": ("jam", "Jamboard files", "a Jamboard file",
        "Jamboard closed on 31 Dec 2024: save it as a PDF while it still opens"),
}
FORM_MIME = "application/vnd.google-apps.form"
NO_EXPORT = {*BY_HAND, FORM_MIME, "application/vnd.google-apps.fusiontable"}      # a Form is rebuilt instead

# Native Google types this engine knows how to round-trip through an OOXML
# export/import, mapped to (export mimeType, file extension). Anything not in
# this map (Forms, Sites, Jamboard, Maps, Fusion Tables, ...) has no export
# representation and is logged SKIPPED_UNEXPORTABLE.
EXPORT_MIME_MAP: dict[str, tuple[str, str]] = {
    "application/vnd.google-apps.document": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docx",
    ),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    "application/vnd.google-apps.presentation": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".pptx",
    ),
    "application/vnd.google-apps.drawing": ("image/png", ".png"),
    "application/vnd.google-apps.script": ("application/vnd.google-apps.script+json", ".json"),
}


def no_copy(mime: str) -> tuple[str, str]:
    """(audit status, why and what a person does, in the one sentence the page shows) for a file Google lets nobody download.
    It says so of a Site or an Earth project to its own owner too: there is nothing to download, and nobody forbade it."""
    if mime in BY_HAND:
        return "SKIPPED_UNEXPORTABLE", "no API can copy {2}: {3}".format(*BY_HAND[mime])
    if mime.startswith("application/vnd.google-apps.") and mime not in (*EXPORT_MIME_MAP, FORM_MIME, "application/vnd.google-apps.vid"):
        return "SKIPPED_UNEXPORTABLE", f"no API can copy a file of this kind ({mime.rsplit('.', 1)[-1]}): its owner makes it again in the new account"
    return "SKIPPED_NO_DOWNLOAD", ("its owner, or a rule of the old Workspace, lets nobody download or copy it: once that is allowed "
                                   "(in the old account, Share and then Settings) the next catch-up migrates it")

# Fields requested on every files.list/files.get call. Keep this the single
# definition so discovery, drive_engine and verify all see the same shape.
# `shared` is here to avoid a call, not to record anything: a file Drive
# reports as unshared has no grants but the owner's, and _sync_acls skips
# owner rows, so listing its permissions can only ever return nothing to do.
# Measured on a live tenant: populated on 504/504 files, and 372 of those
# (74%) were unshared -- so this skips two round trips, the permissions.list
# and the modifiedTime restore behind it, on roughly three files in four.
#
# Deliberately NOT `permissions(...)` inline. Drive does return the grants
# inline and the counts match permissions.list exactly, but it does not
# populate permissionDetails there even when asked -- verified against a
# folder-inherited share, where inline reported 0 inherited and
# permissions.list reported 2. _translate_grants gives each item its own
# shares by that flag.
DRIVE_FILE_FIELDS = (
    "id,name,mimeType,parents,modifiedTime,createdTime,size,md5Checksum,"
    "owners,shared,capabilities(canDownload),shortcutDetails,trashed,"
    "description,starred"
)

# ======================================================================
# OAuth scopes — see README.md section 1.2. These strings must match the
# Domain-Wide Delegation grant in each Admin Console *exactly*.
# ======================================================================
# The baseline grant. Everything here is needed for a default migration, and
# the source side is deliberately read-only: a source credential that cannot
# write is a structural guarantee, not just a policy.
SOURCE_SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/admin.directory.user.readonly",
    # A native file's own API (Sheets, Docs, Slides) needs no scope of its own: Google's references accept
    # drive.readonly and drive for every read Bitport makes there -- spreadsheets.get, spreadsheets.values.batchGet,
    # documents.get, presentations.get, presentations.pages.getThumbnail. Narrowed 27 Dec 2026 with the operator's go
    # (lesson 148, docs/tasks/minimum-requirements.md); the groups scope rides the passes that read groups.
]

TARGET_SCOPES = [
    "https://www.googleapis.com/auth/drive",
    # gmail.modify authorizes messages.insert, labels.create and messages.modify (Gmail's reference): gmail.insert and
    # gmail.labels asked beside it added nothing. Narrowed 27 Dec 2026 (lesson 148).
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/admin.directory.user.readonly",
]

# Opt-in extras. These are kept out of the baseline on purpose: adding a scope
# the Admin Console has not authorised makes *every* call fail with
# `unauthorized_client`, so a feature nobody asked for must never widen the
# grant a working deployment depends on.
GMAIL_SETTINGS_SCOPE = "https://www.googleapis.com/auth/gmail.settings.basic"
# Mailbox DELEGATION sits behind its own scope, separate from the rest of
# settings. Without it delegates().list fails and an assistant silently
# loses access to an executive's mailbox -- no error is raised anywhere,
# and the person affected is rarely the person running the migration.
GMAIL_SHARING_SCOPE = "https://www.googleapis.com/auth/gmail.settings.sharing"
DRIVE_WRITE_SCOPE = "https://www.googleapis.com/auth/drive"
DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
CALENDAR_WRITE_SCOPE = "https://www.googleapis.com/auth/calendar"
CALENDAR_READONLY_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
# Creating accounts. Never added by a migration flag -- only by the explicit
# provision-users command, because this is the one scope that can cost money.
DIRECTORY_WRITE_SCOPE = "https://www.googleapis.com/auth/admin.directory.user"
# Groups are a separate scope from users. A tenant's groups ARE its
# permission model -- distribution lists, shared mailboxes, and every ACL
# that names a group rather than a person -- so migrating files without them
# lands sharing that points at addresses the target does not have.
GROUP_WRITE_SCOPE = "https://www.googleapis.com/auth/admin.directory.group"
# Read on the source by the groups pass, and by the SSO pass to translate a profile assigned to a group.
GROUP_READONLY_SCOPE = "https://www.googleapis.com/auth/admin.directory.group.readonly"
# Rooms and equipment (calendar_resources.py): read on the source, create on
# the target, with the buildings and features a room names.
RESOURCE_READONLY_SCOPE = "https://www.googleapis.com/auth/admin.directory.resource.calendar.readonly"
RESOURCE_WRITE_SCOPE = "https://www.googleapis.com/auth/admin.directory.resource.calendar"
CHAT_SCOPES = [
    "https://www.googleapis.com/auth/chat.spaces",
    "https://www.googleapis.com/auth/chat.messages",
]

# Deleting a space needs its own scope: chat.spaces covers create/list/patch
# but NOT delete, so spaces().delete() returns 403 under CHAT_SCOPES alone.
#
# Deliberately not in CHAT_SCOPES. A migration never deletes a space, and a
# scope the Admin Console has not authorised fails every delegated call for
# that client outright -- adding it there would make Chat migration refuse
# to run on every tenant that had not granted a delete it never needed.
# Only the reset path asks for it, via settings.chat_allow_delete.
CHAT_DELETE_SCOPE = "https://www.googleapis.com/auth/chat.delete"

# Contacts and Tasks. Both have a readonly variant, so the source keeps its
# read-only property; the target needs the write scope to create anything.
CONTACTS_READONLY_SCOPE = "https://www.googleapis.com/auth/contacts.readonly"
# What the SOURCE reads Chat and calendar sharing with. Google's reference accepts
# these for every call the source makes: spaces.list, spaces.members.list,
# spaces.messages.list, spaces.messages.reactions.list, and calendar acl.list.
CHAT_READONLY_SCOPES = ["https://www.googleapis.com/auth/chat.spaces.readonly",
                        "https://www.googleapis.com/auth/chat.messages.readonly"]
CALENDAR_ACLS_READONLY_SCOPE = "https://www.googleapis.com/auth/calendar.acls.readonly"
CONTACTS_WRITE_SCOPE = "https://www.googleapis.com/auth/contacts"
# Gmail's "Other contacts" (people collected from mail): read on the source only, copied as ordinary contacts.
CONTACTS_OTHER_READONLY_SCOPE = "https://www.googleapis.com/auth/contacts.other.readonly"
TASKS_READONLY_SCOPE = "https://www.googleapis.com/auth/tasks.readonly"
TASKS_WRITE_SCOPE = "https://www.googleapis.com/auth/tasks"
KEEP_READONLY_SCOPE = "https://www.googleapis.com/auth/keep.readonly"
KEEP_WRITE_SCOPE = "https://www.googleapis.com/auth/keep"
# Domain shared contacts (GData m8 feed): Google offers no read-only scope for it, so only the target asks for it
# in a run's grant; on the source it is granted by hand, and every request goes through auth.SourceReadOnlyHttp.
SHARED_CONTACTS_SCOPE = "https://www.google.com/m8/feeds"

# SSO. Read on the source, write on the target -- the source tenant's login
# configuration is the last thing that should be editable by a migration.
SSO_READONLY_SCOPE = (
    "https://www.googleapis.com/auth/cloud-identity.inboundsso.readonly")
SSO_WRITE_SCOPE = "https://www.googleapis.com/auth/cloud-identity.inboundsso"
# Listing which third-party apps a user has authorised. Read-only by nature:
# there is no counterpart that creates a grant, because a grant is a person
# consenting and an API that could forge one would be a vulnerability.
TOKENS_READONLY_SCOPE = (
    "https://www.googleapis.com/auth/admin.directory.user.security")
# Which Sheet a Form writes its responses to (forms.get -> linkedSheetId). Read-only.
# The copy of a Form is not linked to the copy of its Sheet and no API can link it --
# linkedSheetId is output-only, and Apps Script's setDestination cannot run as a
# delegated account -- so the pairs are recorded for a person to relink.
FORMS_READONLY_SCOPE = "https://www.googleapis.com/auth/forms.body.readonly"
# Rebuilding a Form on the target through the Forms API (native_api.copy_form). The
# source is only read (FORMS_READONLY_SCOPE): no Form is copied across organisations,
# which made Google drop a "Copy of" into the source owner's Drive (dharan.gov.np).
FORMS_WRITE_SCOPE = "https://www.googleapis.com/auth/forms.body"

# Adding the original participants to a recreated space. Needed by both space
# modes, for different reasons: under `direct` a user cannot post into a space
# they are not in, so without this every message would fall back to the
# migrating user; under `import` the space would otherwise arrive correct in
# content and empty of everyone who was in the conversation.
CHAT_MEMBERSHIP_SCOPE = "https://www.googleapis.com/auth/chat.memberships"
# The source only ever reads the participant list, and unlike the other Chat
# scopes this one does have a read-only variant -- so the source credential
# keeps its read-only property instead of gaining the ability to add people
# to spaces in the tenant being migrated away from.
CHAT_MEMBERSHIP_READONLY_SCOPE = (
    "https://www.googleapis.com/auth/chat.memberships.readonly")

# Target-only, and not optional: every space is created with importMode=True,
# and Chat rejects that outright without this scope --
#   "Creating a space in import mode requires the chat.import authorization
#    scope"  (HTTP 403, observed on all 12 spaces of a live run)
# The source never creates anything, so granting it there would widen the
# read-only source credential for no reason.
CHAT_IMPORT_SCOPE = "https://www.googleapis.com/auth/chat.import"


def read_only_flag(account_id) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "accounts",
                        str(account_id), "government-read-only")


def government_exact_copy(account_id) -> bool:
    """May this migration's government source be copied server-side (exact copies)? On
    unless the operator switched it off (operator, 22 Nov 2026: do not force
    download_upload; the default route is the fastest). Live, dharan.gov.np:
    download_upload rebuilt a Slides deck through .pptx and Google dropped its one soft
    line break. A launch that asks for download_upload still gets it, read-only."""
    return account_id is None or not os.path.isfile(read_only_flag(account_id))


# Passes that read the source as its admin (directory, Cloud Identity, rooms, Chat's member lookups, Keep and the
# shared-contacts feed are delegation-only): off when each user signs in for themselves (SOURCE_AUTH=user).
USER_AUTH_OFF = ("migrate_sso", "migrate_resources", "migrate_shared_contacts", "migrate_keep", "migrate_form_links")

# What a user is asked to allow when they sign in for themselves: their own data, read-only, plus `drive`
# for a server-side copy (files.copy is a create call). openid/email say who signed in.
USER_SIGNIN_SCOPES = ["openid", "https://www.googleapis.com/auth/userinfo.email",
                      "https://www.googleapis.com/auth/drive",
                      "https://www.googleapis.com/auth/gmail.readonly",
                      "https://www.googleapis.com/auth/calendar.readonly",
                      # A calendar's sharing list (calendars/{id}/acl) is not covered by calendar.readonly.
                      "https://www.googleapis.com/auth/calendar.acls.readonly",
                      "https://www.googleapis.com/auth/contacts.readonly",
                      "https://www.googleapis.com/auth/tasks.readonly"]

# Asked for too, but optional: a person who unticks them still signs in, and only their Chat (spaces they are in) and
# Groups (groups they can see) are skipped, by name. The directory a user may read (directory.readonly) stands in for the
# admin's: who has not signed in yet, who wrote a comment, and whose address a Chat sender's users/{id} is.
USER_SIGNIN_OPTIONAL_SCOPES = ["https://www.googleapis.com/auth/chat.spaces.readonly",
                               "https://www.googleapis.com/auth/chat.messages.readonly",
                               "https://www.googleapis.com/auth/chat.memberships.readonly",
                               "https://www.googleapis.com/auth/directory.readonly",
                               "https://www.googleapis.com/auth/cloud-identity.groups.readonly"]


def source_scopes(settings: "Settings") -> list[str]:
    """Scopes the source service account actually needs for this run."""
    scopes = list(SOURCE_SCOPES)
    if settings.transfer_mode in STAGING_MODES or (settings.transfer_mode == "adaptive"
            and not settings.source_read_only
            and (settings.source_domain.lower(), settings.target_domain.lower()) == ("s.sarafgloabalexim.com", "t.sarafgloabalexim.com")):
        # files.copy is a create call, so read-only will not do. This is the
        # trade the mode asks for, and it is why it is not the default.
        # link_flip additionally rewrites permissions on the source, and move
        # moves the file out of it, which the same write scope covers.
        scopes = [DRIVE_WRITE_SCOPE if s == DRIVE_READONLY_SCOPE else s
                 for s in scopes]
    # Gmail settings need nothing more here: every settings READ (filters,
    # sendAs, vacation, forwarding, delegates) accepts gmail.readonly, already in
    # the baseline. They are written on the target, which asks for its own.
    if settings.migrate_groups or settings.migrate_sso:
        scopes.append(GROUP_READONLY_SCOPE)
    if settings.migrate_chat:
        # Read-only, like everything else the source is asked for.
        scopes.extend(CHAT_READONLY_SCOPES)
        scopes.append(CHAT_MEMBERSHIP_READONLY_SCOPE)
        # The seeder and reset_target both act on the SOURCE tenant, and
        # deleting a space needs its own scope -- chat.spaces does not
        # cover delete. Without this branch the flag existed but could
        # never reach a source grant, so the reset went on 403ing.
        if settings.chat_allow_delete:
            scopes.append(CHAT_DELETE_SCOPE)
    if settings.migrate_contacts:
        scopes.append(CONTACTS_READONLY_SCOPE)
        if settings.migrate_other_contacts:
            scopes.append(CONTACTS_OTHER_READONLY_SCOPE)
    if settings.migrate_tasks:
        scopes.append(TASKS_READONLY_SCOPE)
    if settings.migrate_keep:
        scopes.append(KEEP_READONLY_SCOPE)
    # SHARED_CONTACTS_SCOPE is deliberately NOT asked of the source: Google offers no read-only scope for the m8
    # feed, and a migration's source key holds no write scope but `drive`. A source that grants it by hand has its
    # shared contacts moved (shared_contacts mints its own token); one that does not has the step say so and go on.
    if settings.migrate_sso:
        # The SAML profiles only. TOKENS_READONLY_SCOPE (admin.directory.user.
        # security) is not requested: no migration step uses it -- only the SSO
        # inventory's and the reconnect sheet's list of apps each user signed into
        # -- and the same scope can revoke those grants and app passwords.
        scopes.append(SSO_READONLY_SCOPE)
    if settings.migrate_calendar_acls:
        # acl.list is rejected under calendar.readonly (verified: 403), but
        # accepted under calendar.acls.readonly -- no write scope needed.
        scopes.append(CALENDAR_ACLS_READONLY_SCOPE)
    if settings.migrate_resources:
        scopes.append(RESOURCE_READONLY_SCOPE)
    if settings.migrate_form_links or settings.migrate_forms:
        scopes.append(FORMS_READONLY_SCOPE)
    return scopes


def target_scopes(settings: "Settings") -> list[str]:
    """Scopes the target service account actually needs for this run."""
    scopes = list(TARGET_SCOPES)
    if settings.migrate_groups:
        # Write only. Reading is covered by the readonly scope already in
        # TARGET_SCOPES, and the migration needs to create groups and add
        # members on this side only.
        scopes.append(GROUP_WRITE_SCOPE)
    if settings.migrate_resources:
        scopes.append(RESOURCE_WRITE_SCOPE)
    if settings.migrate_gmail_settings:
        scopes.append(GMAIL_SETTINGS_SCOPE)
        # The target needs it too: delegation is CREATED here, and a scope
        # granted on only one side fails at the point of use rather than at
        # setup, which is the pattern this file keeps having to undo.
        scopes.append(GMAIL_SHARING_SCOPE)
    if settings.migrate_chat:
        scopes.extend(CHAT_SCOPES)
        scopes.append(CHAT_MEMBERSHIP_SCOPE)
        # reset_target.py only. Without it every spaces().delete() 403s and
        # the reset reports "0 chat spaces" for a tenant it did not clean.
        if settings.chat_allow_delete:
            scopes.append(CHAT_DELETE_SCOPE)
        # Only `import` needs it, and it is the scope most likely to be
        # refused, so `direct` exists precisely to not ask for it.
        if settings.chat_space_mode == "import":
            scopes.append(CHAT_IMPORT_SCOPE)
    if settings.migrate_contacts:
        scopes.append(CONTACTS_WRITE_SCOPE)
    if settings.migrate_tasks:
        scopes.append(TASKS_WRITE_SCOPE)
    if settings.migrate_keep:
        scopes.append(KEEP_WRITE_SCOPE)
    if settings.migrate_shared_contacts:
        scopes.append(SHARED_CONTACTS_SCOPE)
    if settings.migrate_sso:
        scopes.append(SSO_WRITE_SCOPE)
    if settings.migrate_forms:
        scopes.append(FORMS_WRITE_SCOPE)
    return scopes


def chat_by_default() -> bool:
    """Whether `all` means Chat too (MIGRATE_CHAT, default off)."""
    return _env_bool("MIGRATE_CHAT", False)


def _env_bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")



_CONCURRENT_JOBS_CACHE: dict = {}


def _concurrent_jobs() -> int:
    """How many heavy jobs are already running, including this one.

    Sizing a pool against the whole machine is only correct when this job
    owns it. With concurrent tenant migrations allowed (see
    job_admission.MAX_CONCURRENT_TENANT_JOBS) that assumption is false, and
    two full-size pools on one box is the swap stall resources.py exists to
    prevent. Counting the admission table is how a starting job learns what
    it is sharing with.

    +1 for this process: at the moment Settings is constructed the job has
    usually not been admitted yet, so the table under-reports by exactly
    one. Erring toward more concurrency would mean sizing as though alone.

    Read with a bare sqlite3 connection rather than through
    control_plane_db, and that is not a shortcut: cpdb resolves its path via
    Settings(), so asking it from inside Settings own field defaults
    recurses until the stack ends. Found immediately -- the import hung.
    """
    import os
    import sqlite3

    path = os.getenv("MIGRATION_DB") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "migration.db")
    if not os.path.isfile(path):
        return 1
    # Memoised for a few seconds. Settings() is constructed per request and
    # this opened a fresh SQLite connection every time, which profiled at
    # 5.5% of the API's real CPU. The job count changes when a migration
    # starts or stops, so seconds-old is indistinguishable from current.
    now = time.monotonic()
    cached = _CONCURRENT_JOBS_CACHE.get("v")
    if cached is not None and now < cached[0]:
        return cached[1]
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            n = conn.execute("SELECT COUNT(*) FROM active_jobs").fetchone()[0]
        finally:
            conn.close()
        value = max(1, int(n) + 1)
        _CONCURRENT_JOBS_CACHE["v"] = (time.monotonic() + 5.0, value)
        return value
    except Exception:      # noqa: BLE001 - never break startup over this
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return 1


_AUTO_FAILED: dict = {}


def _auto(key: str, fallback):
    """Machine-sized default from resources.py, with a safe fallback.

    The fallback must never be silent. A bare `except Exception -> fallback`
    is right about not breaking startup and wrong about saying nothing: a
    missing `import time` in this very module made every call here raise
    NameError, so every Settings() quietly took the hardcoded fallback --
    6 workers where the machine supported 16 -- and nothing anywhere said
    the auto-sizing had stopped working. The values were plausible, which is
    exactly why it went unnoticed.

    Warned once per key, because this is read on every Settings()
    construction and a warning per request is its own kind of silence.
    """
    try:
        import resources
        # A process of a pass split N ways owns 1/N of the machine, the same way a
        # job sharing the box with others does (main._run_pass_in_processes).
        share = max(1, int(os.getenv("PROCESS_SHARE", "1") or 1))
        return resources.recommend(concurrent_jobs=_concurrent_jobs() * share)[key]
    except Exception as exc:  # noqa: BLE001 - probing must never break startup
        if key not in _AUTO_FAILED:
            _AUTO_FAILED[key] = str(exc)
            logging.getLogger("config").warning(
                "auto-sizing for %s failed (%s: %s) -- falling back to %r. "
                "This machine's real capacity is NOT being used.",
                key, type(exc).__name__, exc, fallback)
        return fallback


@dataclass
class Settings:
    """Every tunable the engine needs, defaulted from the environment."""

    # -- tenants ----------------------------------------------------------
    source_domain: str = field(default_factory=lambda: os.getenv("SOURCE_DOMAIN", "tenanta.com"))
    target_domain: str = field(default_factory=lambda: os.getenv("TARGET_DOMAIN", "tenantb.com"))
    source_admin: str = field(default_factory=lambda: os.getenv("SOURCE_ADMIN", ""))
    target_admin: str = field(default_factory=lambda: os.getenv("TARGET_ADMIN", ""))
    source_sa_key: str = field(default_factory=lambda: os.getenv("SOURCE_SA_KEY", "./keys/source-sa.json"))
    target_sa_key: str = field(default_factory=lambda: os.getenv("TARGET_SA_KEY", "./keys/target-sa.json"))

    # -- how credentials are obtained -------------------------------------
    # key         : read a downloaded service-account JSON key (the default,
    #               and what README section 1 describes).
    # impersonate : mint tokens through the IAM Credentials API instead, using
    #               whatever identity is already available in the environment.
    #               No key file exists at all, which sidesteps the
    #               disableServiceAccountKeyCreation org policy that Google now
    #               enforces by default on new organisations -- and removes the
    #               only piece of long-lived secret material in the system.
    #               Needs roles/iam.serviceAccountTokenCreator on each service
    #               account, plus <TENANT>_SA_EMAIL naming it.
    # key         : downloaded service-account JSON (default)
    # impersonate : IAM Credentials signJwt -- no key file
    # oauth       : an administrator's browser consent. No GCP project work at
    #               all for the tenant owner, which is the only version a
    #               non-technical user can complete. See oauth_store.py for
    #               what it cannot do (act as arbitrary users without a
    #               Marketplace domain-install).
    auth_mode: str = field(default_factory=lambda: os.getenv("AUTH_MODE", "key"))
    # What this run is for. Only the wizard reads it -- it decides which steps
    # apply, so a real migration never presents the seeder as an outstanding
    # task and a seed-only run is not reported as 3/9 complete forever.
    run_mode: str = field(default_factory=lambda: os.getenv("RUN_MODE", "migrate_only"))
    oauth_client_secrets: str = field(
        default_factory=lambda: os.getenv("OAUTH_CLIENT_SECRETS", "./oauth/client_secret.json")
    )
    oauth_token_dir: str = field(
        default_factory=lambda: os.getenv("OAUTH_TOKEN_DIR", "./oauth")
    )
    # Who the SOURCE is read as. "admin" (default): domain-wide delegation or an admin's grant, as
    # always. "user": no source admin at all (a tenant bought from a vendor who keeps the admin, or
    # personal accounts) -- each user signs in once (user_signin.py) and the source is read with that
    # user's own token, so a run moves exactly the users who signed in. The target is unchanged.
    source_auth: str = field(default_factory=lambda: os.getenv("SOURCE_AUTH", "admin"))
    # The source org's own OAuth client (an Internal app in a Cloud project of that org) and where
    # the users' tokens are kept. Empty: beside the account's keys (keys/<id>/), mode 0600.
    user_oauth_client: str = field(default_factory=lambda: os.getenv("USER_OAUTH_CLIENT", ""))
    user_token_dir: str = field(default_factory=lambda: os.getenv("USER_TOKEN_DIR", ""))
    source_sa_email: str = field(default_factory=lambda: os.getenv("SOURCE_SA_EMAIL", ""))
    target_sa_email: str = field(default_factory=lambda: os.getenv("TARGET_SA_EMAIL", ""))

    # -- persistence / scratch ---------------------------------------------
    db_path: str = field(default_factory=lambda: os.getenv("MIGRATION_DB", "migration.db"))
    scratch_dir: str = field(default_factory=lambda: os.getenv("SCRATCH_DIR", "./scratch"))
    log_file: str = field(default_factory=lambda: os.getenv("LOG_FILE", "migration.log"))
    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))

    # -- concurrency / pacing ------------------------------------------------
    # Sized to the machine actually running the job unless explicitly set.
    # A fixed default is how five workers ended up on an 8 GB laptop with 85%
    # of its swap already in use: the workers stalled on swap long enough for
    # the sockets to time out, which reads as a network fault and sends you
    # debugging the wrong system. See resources.py.
    user_workers: int = field(
        default_factory=lambda: int(os.getenv("USER_WORKERS", "0")) or _auto("user_workers", 6)
    )
    per_user_qps: float = field(
        default_factory=lambda: float(os.getenv("PER_USER_QPS", "0")) or _auto("per_user_qps", 4.0)
    )
    # Concurrent file copies *within* one user's Drive walk.
    #
    # user_workers scales across users; this scales inside one. They solve
    # different halves of the same problem, and only this one shortens the
    # critical path, because a batch cannot finish before its slowest single
    # user and that user is one thread. Measured on the live tenant: 0.66
    # req/s per user against Google's 3 sustained writes/sec/account ceiling
    # -- ~4.6x of unused per-account budget that no amount of extra
    # user_workers can reach.
    #
    # This does NOT raise the per-account rate: every call still passes
    # through the one per-user RateLimiter, so workers interleave into the
    # same bucket. It raises *utilisation* of a ceiling we are far below.
    #
    # Default 4, which is where the arithmetic lands: ~3 target-account
    # writes per file against a 3/sec ceiling means a single user thread
    # needs ~4 files in flight to keep that ceiling fed while each one waits
    # on its own round trip. Past that the limiter is the binding constraint
    # and extra threads only add 429s and context switches, which is why
    # api_server.py refuses a benchmark above 4.
    #
    # This was 1 -- byte-identical to the old serial path -- while the
    # parallel path was being written and reviewed, so that deploying it
    # could not perturb an in-flight benchmark. It was then never turned on,
    # and the migration spent every run since at ~0.66 req/s per user
    # against a ceiling of 3. Set DRIVE_FILE_WORKERS=1 to get the old serial
    # behaviour back.
    drive_file_workers: int = field(
        default_factory=lambda: max(1, int(os.getenv("DRIVE_FILE_WORKERS", "0"))
                                    or _auto("drive_file_workers", 4))
    )
    # Gmail/Calendar items migrated concurrently within ONE user.
    #
    # The mailbox is the largest item count in the system and each message
    # is two round trips (get + insert) that are almost entirely wait. The
    # seeder had the identical shape and fixing it cut per-user wall time
    # 2.3x, measured like-for-like on the same users.
    #
    # Default 4, matching drive_file_workers' reasoning: enough in flight to
    # keep the account's budget fed while each request waits on its own
    # round trip. Gmail's ceiling is looser than Drive's 3/sec, but it is
    # metered per MINUTE as well as per second -- a run at 4 already tripped
    # "Units per minute per user" on the seeder -- so this stays modest and
    # the retry/backoff handles the rest. MAIL_WORKERS=1 restores the old
    # strictly serial path.
    mail_workers: int = field(
        default_factory=lambda: max(1, int(os.getenv("MAIL_WORKERS", "0"))
                                    or _auto("mail_workers", 4))
    )
    # Sustained Drive **read** requests per second, per account.
    #
    # Reads used to be paced by `per_user_qps` (default 4/sec, and auto-tuned
    # down to 3/sec on a small host) purely because that field predates the
    # read/write split. Nothing justified it: reads come out of Drive's
    # 20,000-per-100s pool -- ~200/sec -- not the 3/sec write ceiling, so the
    # old value throttled them roughly 60x below what Google allows while
    # every comment in drive_engine.py called them "effectively free".
    #
    # The 20,000/100s pool is metered per user *and* per project, and
    # `user_workers` users share the project half of it. 12/sec each keeps
    # even 8 concurrent users near 96/sec, comfortably inside 200/sec, with
    # the rest of the headroom left for acl_audit and verify running
    # alongside a migration.
    drive_read_qps: float = field(
        default_factory=lambda: float(os.getenv("DRIVE_READ_QPS", "0")) or 12.0
    )
    # Sustained Drive **write** requests per second, per account. Google's
    # documented ceiling is 3/sec and is explicitly not raiseable on request
    # (support.google.com/a/answer/10445916), so this is a real wall, not a
    # tuning knob -- raising it buys 429s and retry backoff, which is slower.
    # Reads are governed by drive_read_qps above: they come out of the far
    # looser 20,000-per-100s pool (~200/sec) and must not be charged against
    # the write ceiling. See drive_engine._retry().
    # Project-wide Drive ceiling, shared by every worker in this process.
    #
    # drive_read_qps below is PER USER, and each worker holds its own bucket
    # -- so nine concurrent users issue nine times that rate against a quota
    # Google meters per PROJECT. Live, that produced 127,832 failed ACL
    # operations in one run: "Quota exceeded for quota metric 'Queries' and
    # limit 'Requests per minute' ... for consumer project_number:...". The
    # calls were paced correctly and still blew the limit, because the
    # limiter's scope did not match the quota's scope.
    #
    # 40/sec = 2,400/min sits well under any plausible per-project ceiling
    # while being several times what one user alone would sustain. Raise it
    # if your project's quota is known to be higher; this is the number that
    # bounds a wide fan-out, not drive_read_qps.
    drive_project_qps: float = field(
        default_factory=lambda: float(os.getenv("DRIVE_PROJECT_QPS", "40")))

    drive_write_qps: float = field(
        default_factory=lambda: float(os.getenv("DRIVE_WRITE_QPS", "0")) or 3.0
    )

    # -- retry / backoff -----------------------------------------------------
    max_retries: int = 6
    base_backoff: float = 1.0
    max_backoff: float = 60.0

    # -- traversal / export limits -------------------------------------------
    max_recursion_depth: int = 200
    export_size_limit: int = 10 * 1024 * 1024   # files.export hard ceiling
    owned_only: bool = field(default_factory=lambda: _env_bool("OWNED_ONLY", True))
    # Files shared INTO a user from owners OUTSIDE the source org have no owner
    # inside the org, so no user's migration will ever carry them -- without
    # this they are lost. When on, the engine additionally walks the user's
    # "Shared with me" space and copies items whose owners are all from other
    # domains. Colleague-owned (same-domain) shared files are still skipped:
    # their owner migrates them, and copying them too would store the same
    # file once per recipient. Default off because on most tenants it is a
    # no-op (zero external-domain owners) and it costs an extra listing.
    migrate_external_shares: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_EXTERNAL_SHARES", True))
    # Opt-in: re-home a target Drive item that a past clean-up left with no parent (an orphan) into its
    # mapped folder. Off by default so an automatic repair never rearranges a live Drive on a guess;
    # safe because adding a parent to a parentless file cannot displace anything the user placed.
    reparent_orphans: bool = field(
        default_factory=lambda: _env_bool("REPAIR_REPARENT_ORPHANS", False))
    # How (operator, 11 Dec 2026): "access" -- the user's own files go first; what an outsider shared with them is
    # granted to the new account where the user may re-share it, copied (smallest first, while the target's storage
    # keeps a 10% margin) where they may not, and owed beyond that. "copy" -- every item copied, as before
    # (designzgenius.com: 313 GB into a 64 GB pool). A government source never grants: it copies.
    external_shares_mode: str = field(
        default_factory=lambda: (os.getenv("EXTERNAL_SHARES_MODE", "access") or "access").strip().lower())

    # Most target tenants start with nothing but the admin account. Without
    # this, migrate discovers that the hard way: every user fails with
    # invalid_grant against a target address nobody ever created, which
    # reads as a broken migration rather than the missing provisioning step
    # it actually is. On by default -- the common case is a freshly stood
    # up target -- with an escape hatch for a tenant that provisions target
    # accounts through its own IdP and wants a gap in identity_map to fail
    # loudly instead of quietly getting an account created for it.
    auto_provision_users: bool = field(
        default_factory=lambda: _env_bool("AUTO_PROVISION_USERS", True))

    # -- transfer mode ---------------------------------------------------------
    # download_upload : stream every file through this host. Works with a
    #                   strictly read-only source service account, which is
    #                   why it stays the default.
    # server_side     : Google copies the bytes directly into a staging shared
    #                   drive in the target org, and the target user then moves
    #                   them into their My Drive. Much faster (no bytes touch
    #                   this host), keeps native Docs native instead of doing an
    #                   OOXML round trip, sidesteps the 10 MB export ceiling,
    #                   and can carry types that have no export representation
    #                   at all (Forms, Sites, Jamboard).
    #
    #                   The catch, and it is not a small one: files.copy is a
    #                   *create* call made as the source user, so the source
    #                   service account needs the full `drive` scope rather than
    #                   `drive.readonly`. That gives up the structural guarantee
    #                   that a source credential cannot write to the source
    #                   tenant. Opt in deliberately.
    # download_upload : bytes stream through this host. The default, and the
    #                   only mode that needs no extra scope -- but it is also
    #                   what makes a memory-constrained host stall until the
    #                   sockets time out.
    # server_side     : files.copy into a staging shared drive in the target
    #                   org, then move out to the target user's My Drive.
    #                   Google moves the bytes; nothing touches this machine.
    #                   Needs the write Drive scope on the source.
    # link_flip       : DEPRECATED, benchmark-only. server_side, but each file
    #                   is first published to "anyone with the link" and
    #                   restored afterwards. Lost the A/B decisively
    #                   (2026-08-09): 1.55x slower AND leaked 93 target files
    #                   as publicly link-shareable (the temporary source grant
    #                   is inherited by files.copy and restore_one() only strips
    #                   it from the source). Kept for regression/benchmark
    #                   reproducibility; do not run on a live migration.
    #                   See link_transfer.py.
    # How many shared drives migrate at once. A tenant's shared drives are
    # independent trees with no ordering between them, and the per-drive work
    # is almost entirely waiting on Google -- which overlaps well. Quota-safe
    # at any value: every DriveMigrator shares the process-wide adaptive
    # project limiter, so N drives in flight present the same total rate as
    # one, they just stop taking turns to wait for it.
    #
    # 2, not the core count: in download_upload mode each drive in flight
    # also holds file buffers, and this is the constant resources.py sizes
    # its whole memory budget around. A real win over serial without turning
    # a small VPS into the swap stall that module exists to prevent.
    shared_drive_workers: int = field(
        default_factory=lambda: int(os.getenv("SHARED_DRIVE_WORKERS", "0")) or 2
    )
    # Set by __post_init__ for a government source: reads only, enforced by Google.
    source_read_only: bool = False
    transfer_mode: str = field(
        default_factory=lambda: os.getenv("TRANSFER_MODE", "server_side")
    )
    # files.copy() preserves content checksums by contract -- the whole reason
    # server_side never streams bytes through this host. Verifying the returned
    # md5 is nearly free (it comes back in the copy response, not a second
    # call), but it can false-positive when the source file changed between the
    # listing and the copy. The A/B compared checksums for exactly this; with
    # the comparison phase over, a mismatch is logged and the file still counts
    # as transferred rather than failed.
    verify_server_side_md5: bool = field(
        default_factory=lambda: _env_bool("VERIFY_SERVER_SIDE_MD5", False)
    )
    staging_drive_prefix: str = field(
        default_factory=lambda: os.getenv("STAGING_DRIVE_PREFIX", "MIGRATION-STAGING")
    )

    # -- optional passes -------------------------------------------------------
    # ACL grants for one file are sent in a single HTTP round trip instead of
    # one permissions.create call per grantee. Round trips dominated the A/B
    # timing (p50 ~550ms/call), and files commonly carry 2-5 grants, so this
    # cuts the ACL phase's wall clock by roughly that factor. The BatchHttpRequest
    # is built and torn down per file; batch_size is per-request-in-batch, not
    # across files (cross-file batching would need a whole-engine post-pass).
    # A comment written to a Google Doc or Sheet moves its modifiedTime about three minutes
    # LATER, to the comment's own write time -- measured on a scratch tenant: a restore made
    # in the meantime holds for ~180 s and is then overwritten; grants, restores alone and
    # a bare create never did it. So the time of a commented file is put back only once that
    # has landed (drive_engine._verify_modified_times waits this long after the last comment).
    mtime_settle_sec: int = field(
        default_factory=lambda: max(0, int(os.environ.get("MTIME_SETTLE_SEC") or 240)))
    acl_batch_size: int = field(
        default_factory=lambda: int(os.getenv("ACL_BATCH_SIZE", "20"))
    )
    # Gmail filters need gmail.settings.basic on both tenants, which the
    # baseline grant deliberately does not include. Off unless asked for.
    migrate_gmail_settings: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_GMAIL_SETTINGS", True)
    )
    # A run whose mail the DMS moves (mail_mode "dms") still carries Gmail's settings and labels:
    # set by api_server._mail_plan, read by main.migrate_user.
    gmail_settings_without_mail: bool = field(
        default_factory=lambda: _env_bool("GMAIL_SETTINGS_WITHOUT_MAIL", False)
    )
    # A Drive URL names a file by id alone -- there is no domain in it -- and
    # files.copy mints a new id, so every Drive link inside migrated mail
    # still points at the source file and dies with the source tenant.
    # Rewriting them repoints the ones we can reach. Opt-in because it
    # rewrites message bodies, which invalidates their DKIM signatures:
    # harmless in normal use, disqualifying under a legal hold. Requires
    # Drive to have been migrated first, or there is no mapping to resolve.
    # Migrate only the messages that actually contain a Drive link, and leave
    # the rest to DMS.
    #
    # The point is the split of costs. Google caps sustained inserts at
    # 3/sec/account and will not raise it, so a full engine mail pass is
    # bounded by its writes. Link-bearing mail is a small slice -- measured
    # at 8% on this corpus -- so inserting only those and handing the other
    # 92% to DMS keeps the one thing DMS cannot do (rewriting links, because
    # Google moves the bytes and this engine never holds them) while paying
    # the 3/sec ceiling on a fraction of the mail.
    #
    # The filter runs AFTER the fetch and decodes each part, not as a Gmail
    # query and not over raw bytes. Both alternatives were measured and both
    # are wrong.
    #
    # A Gmail query misses the quoted-printable HTML mail: seven forms were
    # tried, the best found 6 of 8 and has:link found 0 of 8. Those two are
    # exactly the messages worth rewriting.
    #
    # Scanning raw bytes fails the other way, and worse. A 76-column QP fold
    # lands between the host and the id, so the raw bytes read
    # "drive.google.com/uc=\r\n?export=..." and no pattern that forbids
    # whitespace can span it -- the same two messages missed again.
    #
    # Decoded, on a real mailbox: 8 of 300 messages carry a link, 2.7%. So
    # inserting only those and handing the rest to DMS pays Google's
    # 3/sec/account ceiling on a fortieth of the mail, while keeping the one
    # thing DMS cannot do -- rewriting links, because Google moves the bytes
    # and this engine never holds them.
    mail_only_with_links: bool = field(
        default_factory=lambda: _env_bool("MAIL_ONLY_WITH_LINKS", False)
    )
    # A SAMPLE run: consider at most this many items of each service per user, and
    # leave the user unfinished. None (the default) is an ordinary migration.
    #
    # Unfinished matters as much as small: a sample that marked a user DONE would be
    # skipped by the next full migration, and the rest of their data would never be
    # copied while every screen said the user was done. See main.migrate_user.
    # In a sample, files larger than this are skipped rather than counted. A sample is
    # small on purpose, and every file in it has to be small enough to compare byte
    # for byte afterwards (verify_sample.MAX_COMPARE_BYTES) -- otherwise it copies a
    # few 50 MB files and checks almost nothing. Ignored outside a sample.
    sample_max_file_bytes: int = field(
        default_factory=lambda: int(float(os.environ.get("SAMPLE_MAX_FILE_MB") or 10) * 1024 * 1024)
    )
    sample_limit: int | None = field(
        default_factory=lambda: (int(os.environ["SAMPLE_LIMIT"])
                                 if (os.environ.get("SAMPLE_LIMIT") or "").strip().isdigit()
                                 and int(os.environ["SAMPLE_LIMIT"]) > 0 else None)
    )
    # Verify each user when their migration finishes (verify_sample.verify_user), on
    # its own threads so a slow check never holds a migration worker. It reads the
    # user's own ledger and compares a bounded, evenly spaced sample of `per_service`
    # items of each service against both tenants -- every item of a real user would
    # cost more API calls than the migration did. It writes nothing to either tenant.
    verify_on_complete: bool = field(default_factory=lambda: _env_bool("VERIFY_ON_COMPLETE", True))
    migration_checks_enabled: bool = field(default_factory=lambda: _env_bool("MIGRATION_CHECKS", True))
    # Routine mail completion is cheap accounting; full body/label verification
    # is an explicit option, never implied by matching counts.
    mail_completion_check: str = field(default_factory=lambda: os.getenv("MAIL_COMPLETION_CHECK", "counts").strip().lower())
    # Split mail: "search" reads only the bodies Gmail's own search names as link
    # candidates; "exhaustive" reads every message. Search is not proof of coverage.
    # Measured 2026-10-30 (audit@s., 758 messages): Gmail search found 0 of 9 known link messages (best
    # sender query 5 of 9), so exhaustive is the default; "search" is an explicit, lossy choice.
    mail_link_scan: str = field(default_factory=lambda: os.getenv("MAIL_LINK_SCAN", "exhaustive").strip().lower())
    # The scan only reads. It was held to per_user_qps (3/s) and took 257 s; 10/s took 79 s, 25/s 33 s,
    # 40/s 23 s (messages.get is 5 of Gmail's 250 quota units per user per second).
    mail_scan_qps: float = field(default_factory=lambda: float(os.getenv("MAIL_SCAN_QPS", "30")))
    mail_scan_workers: int = field(default_factory=lambda: max(1, int(os.getenv("MAIL_SCAN_WORKERS", "36"))))
    first_pass_acceptance: bool = field(default_factory=lambda: _env_bool("FIRST_PASS_ACCEPTANCE", True))
    acceptance_repair_rounds: int = field(default_factory=lambda: min(2, max(0, int(os.getenv("ACCEPTANCE_REPAIR_ROUNDS", "1")))))
    verification_cache_enabled: bool = field(default_factory=lambda: _env_bool("VERIFICATION_CACHE", True))
    adaptive_sandbox_only: bool = field(default_factory=lambda: _env_bool("ADAPTIVE_SANDBOX_ONLY", True))
    adaptive_require_native_copy: bool = field(default_factory=lambda: _env_bool("ADAPTIVE_REQUIRE_NATIVE_COPY", True))
    adaptive_binary_server_threshold: int = field(default_factory=lambda: max(0, int(os.getenv("ADAPTIVE_BINARY_SERVER_THRESHOLD", "0"))))

    auto_repair_on_verification: bool = field(default_factory=lambda: _env_bool("AUTO_REPAIR_ON_VERIFICATION", True))
    verify_sample_per_service: int = field(
        default_factory=lambda: max(1, int(os.environ.get("VERIFY_SAMPLE_PER_SERVICE") or 25)))
    # Same trigger and the same off-thread queue as verify_on_complete above, but an
    # exhaustive count instead of a sample: every item on both sides, not just 25 of
    # each kind. Heavier per user, so its own flag -- a tenant where that cost is too
    # much can turn it off and keep the sampled one-to-one check running.
    # Off by default now: done inside the run it re-listed both tenants for each user
    # after EVERY pass, on the one CPU core the copy itself needs. A run launched from
    # the API tallies every user once it and its repair are over (api_server
    # _start_tally_after_repair); TALLY_ON_COMPLETE=true brings the per-user hook back.
    tally_on_complete: bool = field(default_factory=lambda: _env_bool("TALLY_ON_COMPLETE", False))
    # How many OS processes each pass is split across (main._run_pass_in_processes).
    # 0 = size it from the box at the start of every pass (resources.auto_processes);
    # a number pins it. More than one gets past the interpreter lock (~1.1 cores).
    migrate_processes: int = field(
        default_factory=lambda: max(0, int(os.getenv("MIGRATE_PROCESSES", "0") or 0)))
    # Redo mail that was migrated before rewriting was switched on.
    #
    # Off, and destructive, so it stays opt-in. A migrated message cannot be
    # edited -- Gmail has no API for it -- so the only repair is to trash the
    # target copy, forget the mapping and insert a corrected one. Trash, not
    # delete: recoverable for 30 days if this turns out to be the wrong call.
    #
    # Only messages a rewrite would actually change are touched; the rest are
    # left exactly as they are, so the cost is one source read per already-
    # migrated message and nothing else moves.
    redo_unrewritten_links: bool = field(
        default_factory=lambda: _env_bool("REDO_UNREWRITTEN_LINKS", False)
    )
    # On by default. Off was the wrong default in the one way that matters:
    # doing nothing produced the unrecoverable outcome. A migration run as
    # shipped rewrote no links, so every Drive URL in the migrated mail kept
    # naming a source file, and when the source tenant was deleted they all
    # died at once -- with no way back, because the source file is gone and
    # the target copy has a different id.
    #
    # Mail that comes before a file it names is put right once the file has a
    # copy (link_pending). Split mode holds such mail instead, so there
    # gmail_engine refuses to start when Drive has not migrated yet: a loud
    # refusal beats a clean-looking run that quietly cost the customer every
    # link in their mail.
    rewrite_drive_links: bool = field(
        default_factory=lambda: _env_bool("REWRITE_DRIVE_LINKS", True)
    )
    # Drive comments need no extra scope, but they cost an extra API call per
    # file and cannot preserve the original author, so they are opt-in too.
    # ON by default. A comment thread is the argument that produced the
    # document, and a migration that silently drops it delivers the file
    # and loses the reasoning -- which nobody notices until they go looking
    # for a decision months later. It was off to save API calls; that is
    # the wrong side of the trade for content somebody wrote by hand.
    # MIGRATE_COMMENTS=0 turns it off on a tenant where the call volume
    # genuinely matters.
    migrate_comments: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_COMMENTS", True)
    )
    # Post each migrated comment as its author's target account (domain-wide delegation), not as the file's
    # owner with the author named in the text. The original date is not carried: no API can set it.
    comments_as_author: bool = field(
        default_factory=lambda: _env_bool("COMMENTS_AS_AUTHOR", True))
    # Resolve a run's own resolvable failures when it finishes, so the count
    # an operator reads is the residue that needs them. Live, that was the
    # difference between 119,600 and roughly 28,000.
    auto_repair: bool = field(
        default_factory=lambda: _env_bool("AUTO_REPAIR", True)
    )
    # Google Chat. Needs chat.spaces/chat.messages on BOTH tenants, plus the
    # Chat service switched on for each organisation and a Chat app configured
    # in the Cloud console. Original message timestamps cannot be preserved --
    # see chat_engine.py -- so this is a deliberate, documented trade.
    # OFF by default since 2026-10-31 (operator): `all` no longer includes Chat. MIGRATE_CHAT=true
    # brings it back, and naming `--services chat` still selects it for one run.
    migrate_chat: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_CHAT", False)
    )
    chat_space_mode: str = field(
        default_factory=lambda: os.getenv("CHAT_SPACE_MODE", "import").strip().lower()
    )
    # Asks for CHAT_DELETE_SCOPE. Only reset_target.py sets it: a migration
    # never deletes a space, and requesting a delete the Admin Console has
    # not authorised would fail every Chat call for the whole run.
    chat_allow_delete: bool = field(
        default_factory=lambda: _env_bool("CHAT_ALLOW_DELETE", False)
    )
    # Off by default, despite both being cheap and worth having. Turning them
    # on adds scopes, and a scope the Admin Console has not authorised makes
    # *every* call fail with unauthorized_client -- so defaulting these to True
    # would break existing deployments on upgrade, for a feature nobody asked
    # for. Enable them deliberately, alongside the scope grant.
    # Explicit, because the library default is 100 MB and that is the number
    # resources.py has to budget against per worker. 8 MB keeps per-worker peak
    # buffer predictable without making small-file transfers chatty.
    download_chunk_bytes: int = field(
        default_factory=lambda: int(os.getenv("DOWNLOAD_CHUNK_BYTES",
                                              str(8 * 1024 * 1024)))
    )
    migrate_contacts: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_CONTACTS", True)
    )
    # Gmail's "Other contacts" copied as ordinary contacts (group contacts_engine.OTHER_GROUP): compose suggests
    # from them. Optional pass: switched off by name where the source has not granted contacts.other.readonly.
    migrate_other_contacts: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_OTHER_CONTACTS", True)
    )
    migrate_tasks: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_TASKS", True)
    )
    # Keep notes (keep_engine) per user; the domain's shared contacts (shared_contacts) once per
    # whole-tenant run. On like every pass; a tenant that has not granted the scope switches it off
    # (fidelity.drop_ungranted).
    migrate_keep: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_KEEP", True)
    )
    migrate_shared_contacts: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_SHARED_CONTACTS", True)
    )
    # Off by default and deliberately separate from the per-user services:
    # writing an SSO profile changes how *everyone* signs in, including the
    # admin running the migration, and a mistake locks the tenant out.
    migrate_sso: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_SSO", True)
    )
    # Record each Form's responses Sheet, so the pair can be relinked by hand on the
    # target (Migration detail lists them). Read-only on the source.
    migrate_form_links: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_FORM_LINKS", True)
    )
    # Rebuild a Form on the target through the Forms API when nothing else can carry
    # it (native_api.copy_form): read-only on the source, forms.body on the target.
    migrate_forms: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_FORMS", True)
    )
    # A file Google flags as possibly harmful is downloaded with the warning acknowledged
    # (still a read) and recorded COPIED_FLAGGED; false leaves it FAILED.
    copy_flagged_files: bool = field(
        default_factory=lambda: _env_bool("COPY_FLAGGED_FILES", True)
    )
    # Creating groups on the target. Reading them needs nothing extra --
    # admin.directory.group.readonly is already in the base scopes, which is
    # why the inventory worked while the migration could not: the write scope
    # was added inside auth.directory() and never reached source_scopes /
    # target_scopes, so it never appeared in the line an admin pastes into
    # Admin Console. A scope nobody can grant is a feature nobody can run,
    # and it failed at token-mint with unauthorized_client rather than
    # anywhere that named the missing scope.
    migrate_groups: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_GROUPS", True)
    )
    # Secondary calendars: everything beyond 'primary'. Works with the
    # read-only baseline grant.
    migrate_secondary_calendars: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_SECONDARY_CALENDARS", True)
    )
    # Calendar sharing rules. Separate flag because acl.list has no read-only
    # variant -- it needs the full `calendar` scope on the SOURCE tenant, so
    # turning this on gives up source read-only-ness for Calendar.
    migrate_calendar_acls: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_CALENDAR_ACLS", True)
    )
    # Rooms and equipment, recreated on the target and mapped, so a meeting
    # booked in a room still names one (calendar_resources.py). Directory
    # scopes on both sides, hence a flag of its own.
    migrate_resources: bool = field(
        default_factory=lambda: _env_bool("MIGRATE_RESOURCES", True)
    )

    # -- quota governance -----------------------------------------------------
    daily_upload_cap_gb: float = field(
        default_factory=lambda: float(os.getenv("DAILY_UPLOAD_CAP_GB", "750"))
    )

    # -- run mode --------------------------------------------------------------
    dry_run: bool = False

    # -- SaaS account scoping ---------------------------------------------
    # None (every call site before this field existed, and every call site
    # since that has no reason to be account-scoped -- CLI scripts, the
    # bootstrapped legacy deployment) means "behave exactly as before":
    # read tenant config from the environment/env.sh. Set, it means "this
    # request belongs to one SaaS customer" -- domains, admins, key paths
    # and db_path all get overridden from that account's own
    # tenant_configs row in __post_init__ below, instead of os.environ.
    # Deliberately NOT a `field(default_factory=...)` reading an env var:
    # there is no sane environment variable for "which of many customers is
    # this", it has to come from whoever resolved a session/request.
    account_id: int | None = None

    def effective_upload_cap(self) -> int:
        """The per-target-user daily upload ceiling, in bytes."""
        return int(self.daily_upload_cap_gb * 1024**3)

    def __post_init__(self) -> None:
        if self.account_id is not None:
            self._load_account_tenant_config()
        # One process's own copy of the ledger, for ab_transfer's side-by-side arms: a ledger is
        # per account, so without this every arm of one account would share (and clear) one.
        # Set only in an arm's child processes, never in a shared one.
        if os.getenv("BITPORT_LEDGER"):
            self.db_path = os.environ["BITPORT_LEDGER"]
        if (self.account_id is not None and self.source_auth == "admin" and self.target_sa_key
                and os.path.isfile(os.path.join(os.path.dirname(self.target_sa_key), "user-oauth-client.json"))):
            # The operator uploaded the source org's sign-in app for this account (Status > Sign-ins): no source admin.
            self.source_auth = "user"
        if self.source_auth == "user":
            # A user's own grant reads only that user's own data: nothing that needs the source admin.
            for flag in USER_AUTH_OFF:
                setattr(self, flag, False)
            # No source admin means no DMS (Google's migration app needs the source admin's approval), so nothing would
            # ever move the mail split mode defers -- and one link to a colleague who never signs in held the whole
            # mailbox (proof run, p137, 9 Dec 2026). The engine moves all of it, rewriting what it can map.
            self.mail_only_with_links = False
            keys = os.path.dirname(self.target_sa_key or "") or "."
            self.user_oauth_client = self.user_oauth_client or os.path.join(keys, "user-oauth-client.json")
            self.user_token_dir = self.user_token_dir or os.path.join(keys, "user-tokens")
        if self.transfer_mode == "adaptive" and self.adaptive_sandbox_only and (
                self.source_domain.lower(), self.target_domain.lower()) != ("s.sarafgloabalexim.com", "t.sarafgloabalexim.com"):
            raise ValueError("Adaptive transfer is restricted to the explicit s. to t. sandbox pair")
        # A government source is only ever READ. A server-side copy (the default since
        # 22 Nov 2026) asks for `drive` and auth.ReadOnlyDrive holds the source to reads
        # plus files.copy into staging; a launch that asks for download_upload asks for no
        # Drive write scope at all, and Google enforces it. Bitport's own guard
        # (auth.ReadOnlyDrive) stays, but no longer has to be the thing that holds.
        # The one exception is the operator's own switch (government_exact_copy): a
        # server-side copy, so the grant holds `drive` and auth.ReadOnlyDrive is what
        # holds the source to reads plus that one copy. Only server_side: move and
        # link_flip still fall to download_upload.
        import domain_guard
        if domain_guard.is_government(self.source_domain or ""):
            if self.transfer_mode in ("move", "link_flip") and government_exact_copy(self.account_id):
                self.transfer_mode = "server_side"     # both write to the source; a copy does not
            if not (self.transfer_mode == "server_side" and government_exact_copy(self.account_id)):
                self.source_read_only = True
                self.transfer_mode = "download_upload"
        # An unrecognised transfer mode used to be accepted and silently behave
        # as download_upload, because every check was `== "server_side"`. So a
        # typo, or a mode that is documented but not yet wired, quietly
        # streamed every byte through this host -- the exact behaviour someone
        # setting TRANSFER_MODE is usually trying to avoid.
        if self.transfer_mode not in TRANSFER_MODES:
            raise ValueError(
                f"TRANSFER_MODE={self.transfer_mode!r} is not recognised. "
                f"Valid modes: {', '.join(TRANSFER_MODES)}"
            )
        # Same reasoning as above: falling back to the default would silently
        # request chat.import for someone who set CHAT_SPACE_MODE to avoid it,
        # and the run would then fail preflight for a reason they just fixed.
        if self.chat_space_mode not in CHAT_SPACE_MODES:
            raise ValueError(
                f"CHAT_SPACE_MODE={self.chat_space_mode!r} is not recognised. "
                f"Valid modes: {', '.join(CHAT_SPACE_MODES)}"
            )
        root = os.path.dirname(os.path.abspath(__file__))
        for attr in ("source_sa_key", "target_sa_key", "db_path", "scratch_dir", "log_file", "oauth_client_secrets", "oauth_token_dir"):
            val = getattr(self, attr)
            if val and not os.path.isabs(val):
                setattr(self, attr, os.path.abspath(os.path.join(root, val)))

    def _load_account_tenant_config(self) -> None:
        """Override tenant fields from this account's own tenant_configs
        rows, in place of env.sh/os.environ. Runs before the path-resolution
        loop above, so anything it sets (db_path, the sa_key paths) still
        goes through the same relative->absolute handling every other call
        site gets.

        Lazy import: control_plane_db is control-plane-only machinery
        (imports the stdlib sqlite3 wrapper, nothing heavier), and config.py
        is imported by CLI scripts that have no reason to pull it in when
        account_id is never set -- the same lazy-import shape
        control_plane_db.py itself already uses for `from config import
        Settings` inside `_db_path()`.
        """
        import control_plane_db as cpdb

        with cpdb.ro() as conn:
            rows = conn.execute(
                "SELECT side, domain, admin_email, sa_key_path, db_path "
                "FROM tenant_configs WHERE account_id=?", (self.account_id,)
            ).fetchall()
        if not rows:
            raise ValueError(
                f"no tenant_configs rows for account_id={self.account_id} -- "
                "was accounts_auth.create_account() ever called for it?")
        # account_id 1 is, specifically and only, the bootstrapped legacy
        # deployment (accounts_auth.bootstrap_legacy_account) -- its whole
        # point is to track env.sh live, since that file is still this
        # account's real source of truth. Every OTHER account's row starts
        # NULL until its own Quick Setup fills it in, and NULL there must
        # mean "not configured yet", not "borrow account 1's domain" --
        # falling through to the env-derived default here leaked the live
        # production tenant's domain into a brand-new account's error
        # messages before a single tenant_configs row had been written.
        is_legacy = self.account_id == 1
        for row in rows:
            if row["side"] == "source":
                self.source_domain = row["domain"] or (self.source_domain if is_legacy else "")
                self.source_admin = row["admin_email"] or (self.source_admin if is_legacy else "")
                self.source_sa_key = row["sa_key_path"] or self.source_sa_key
            elif row["side"] == "target":
                self.target_domain = row["domain"] or (self.target_domain if is_legacy else "")
                self.target_admin = row["admin_email"] or (self.target_admin if is_legacy else "")
                self.target_sa_key = row["sa_key_path"] or self.target_sa_key
            # Both rows carry the same db_path (one ledger per account, not
            # per side) -- take it from whichever row has it set.
            if row["db_path"]:
                self.db_path = row["db_path"]

