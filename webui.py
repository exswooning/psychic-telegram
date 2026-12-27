"""
webui.py
========
Browser front-end for the migration: live status, one-click actions, streaming
output.

Security posture — read this before changing the bind address
-------------------------------------------------------------
This process runs commands on the host. That makes it a remote-code-execution
surface, so it is built to be hard to expose by accident:

* It binds to **127.0.0.1** only. Reach it over an SSH tunnel:

      ssh -L 8080:localhost:8080 root@your-vps
      # then open http://localhost:8080

* There is **no arbitrary command execution**. The browser can only name an
  action from ACTIONS below; the server maps that name to a fixed argv list.
  Nothing the client sends is ever concatenated into a shell string, and
  `shell=True` appears nowhere.

* Destructive actions are marked `destructive` and require the client to echo
  back a confirmation phrase the server checks. That is a guard against a
  mis-click, not against an attacker -- the real protection is the loopback
  bind.

* `--host` exists for unusual setups but prints a loud warning. Binding this
  to a public interface would hand anyone who finds the port a root shell in
  all but name.

No dependencies beyond the standard library, deliberately: this should not
need a pip install on a migration host at 2am.

    python3 webui.py                 # http://127.0.0.1:8080
    python3 webui.py --port 9000
"""

from __future__ import annotations

import argparse
import contextlib  # noqa: F401 -- used by its split-out modules (core.X) and by tests
import html
import hmac
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
sys.modules.setdefault("webui", sys.modules[__name__])  # its split-out modules import webui as core, also when run as a script
import threading
import traceback
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import account_context  # the one rule both servers answer with
import accounts_auth  # stdlib-only itself; does not break the no-pip-install promise
import fleet_agent  # stdlib-only; shares the process-scan naming rule  # noqa: F401 -- used by its split-out modules (core.X) and by tests
import control_plane_db as cpdb  # stdlib-only; the audit log lives here
import job_admission  # same -- control_plane_db is stdlib-only too
import job_queue        # same -- the waiting room for jobs over the cap

try:
    from wizard import State, build_steps
except Exception:  # noqa: BLE001 - the UI should still load and say why
    State = None
    build_steps = None

log = logging.getLogger("webui")

PY = sys.executable
# This deployment's root. Jobs run from here unless told otherwise (see
# Job.start), so a relative path in an action's argv resolves against it.
HERE = os.path.dirname(os.path.abspath(__file__))

# ----------------------------------------------------------------------
# The complete set of things the browser may ask for. Anything not here
# cannot be run, however the request is crafted.
# ----------------------------------------------------------------------
# Read once at import, and that is the point. The file says what was copied to
# the box; reading it at import means this value can only change when the
# process restarts, so it reports what the RUNNING process loaded rather than
# what happens to be on disk. A deploy that copied but failed to restart is
# exactly the case that once had me reporting a change as landed when the old
# code was still answering requests.
def _deployed_commit():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "DEPLOYED_COMMIT")) as fh:
            return fh.read().strip() or "unknown"
    except OSError:
        return "unknown"


DEPLOYED_COMMIT = _deployed_commit()


ACTIONS: dict[str, dict] = {
    "preflight": {
        "label": "Preflight",
        "blurb": "Mint a token and make one call per user, both tenants.",
        "argv": [PY, "main.py", "preflight"],
    },
    "scope": {
        "label": "Show scope + required OAuth",
        "blurb": "What migrates, and the exact scopes this config needs.",
        "argv": [PY, "main.py", "scope"],
    },
    "export_scope": {
        "label": "Export SCOPE.md",
        "blurb": "Write the scope matrix to SCOPE.md for the approval ticket.",
        "argv": [PY, "main.py", "scope", "--format", "markdown", "--out", "SCOPE.md"],
    },
    "restore_direct_grants": {
        "label": "Restore direct sharing",
        "blurb": "Put back a direct grant a file held on top of one inherited from "
                 "its folder (commenter on the file, reader through the folder) -- "
                 "dropped by runs before the fix. Reads every migrated file's "
                 "sharing once; writes only the missing grants.",
        "argv": [PY, "main.py", "restore-direct-grants"],
    },
    "discover": {
        "label": "Discover",
        "blurb": "Read-only scan: counts, depth, size, duration estimate.",
        "argv": [PY, "main.py", "discover", "--include-mail"],
    },
    "check_seed_accounts": {
        "label": "Check seed accounts",
        "blurb": "Verify the accounts the seeder will target exist -- every "
                 "user the source tenant already has, or the 5-user default "
                 "if that lookup cannot run.",
        "argv": [PY, "check_seed.py", "accounts"],
    },
    "check_seed_scopes": {
        "label": "Check seed scopes",
        "blurb": "Verify the seeder's write scopes are authorised "
                 "(incl. admin.directory.user).",
        "argv": [PY, "check_seed.py", "scopes"],
    },
    "init_db": {
        "label": "Create database + load identities",
        "blurb": "Reads identities.csv into identity_map. Safe to re-run.",
        "argv": [PY, "main.py", "init-db", "--identities", "identities.csv"],
    },
    "init_db_auto": {
        "label": "Load identities by matching localparts",
        "blurb": "Reads the source directory live and maps each user to the "
                 "same localpart on the target domain, including users the "
                 "target does not have yet so provision-users can create "
                 "them. Needs delegation first. Creates no accounts.",
        # --include-missing is not optional here, whatever its flag name
        # suggests. Without it auto-map pairs only accounts that ALREADY
        # exist on the target, while provision-users only creates accounts
        # already in identity_map -- so on a fresh target neither command
        # can start the other. main.py's own comment records the observed
        # result: a target holding only info@ mapped 1 of 201 source users
        # and reported "nothing to create", correctly and uselessly. This
        # button is reached from the wizard, whose whole premise is a target
        # that has not been provisioned yet.
        "argv": [PY, "main.py", "init-db", "--auto-map", "--include-missing"],
    },
    "provision_dry": {
        "label": "Provision users (dry run)",
        "blurb": "Report which target accounts are missing. Creates nothing.",
        "argv": [PY, "main.py", "provision-users", "--tenant", "target", "--dry-run"],
    },
    "provision": {
        "label": "Create the missing target accounts",
        "blurb": "Only ever creates; existing addresses are left untouched.",
        "argv": [PY, "main.py", "provision-users", "--tenant", "target", "--yes"],
        "destructive": True,
        "confirm": "CREATE",
    },
    "migrate_dry": {
        "label": "Migrate (dry run)",
        "blurb": "Log every intended write, perform none.",
        "argv": [PY, "main.py", "--dry-run", "migrate"],
    },
    "migrate": {
        "label": "Migrate",
        "blurb": "The real copy. Resumable — safe to interrupt.",
        "argv": [PY, "main.py", "migrate", "--services", "drive,gmail,calendar"],
        "destructive": True,
        "confirm": "MIGRATE",
    },
    "delta": {
        "label": "Delta pass",
        "blurb": "Catch up anything changed since the bulk copy.",
        "argv": [PY, "main.py", "delta", "--services", "drive,gmail,calendar",
                 "--days", "2"],
    },
    "verify": {
        "label": "Verify",
        "blurb": "Ask the target directly and compare against source.",
        "argv": [PY, "verify.py", "--samples", "25"],
    },
    "report": {
        "label": "Report",
        "blurb": "Per-user counts and outstanding failures.",
        "argv": [PY, "main.py", "report"],
    },
    "resolve_dry": {
        "label": "Resolve failures (dry run)",
        "blurb": "Show what a retry of FAILED items would do.",
        "argv": [PY, "resolve_failures.py", "--dry-run"],
    },
    "calendar_links_dry": {
        "label": "Repair calendar links (dry run)",
        "blurb": "Count meeting descriptions still pointing at source Drive "
                 "files. Calendar copied these verbatim, so they rot exactly "
                 "like links in mail.",
        "argv": [PY, "repair_calendar_links.py"],
    },
    "calendar_links": {
        "label": "Repair calendar links",
        "blurb": "Patch the events in place. An event can be edited, so "
                 "nothing is created or destroyed -- unlike the mail repair.",
        "argv": [PY, "repair_calendar_links.py", "--apply"],
        "confirm": "REPAIR",
    },
    "link_dupes_dry": {
        "label": "Duplicate repair copies (dry run)",
        "blurb": "Count the extra copies the old non-idempotent link repair "
                 "left behind. Counts excess over the source, because a "
                 "source mailbox can legitimately hold duplicate Message-IDs.",
        "argv": [PY, "cleanup_link_repair_duplicates.py"],
    },
    "link_dupes": {
        "label": "Trash duplicate repair copies",
        "blurb": "Trash the surplus copies, keeping the one the ledger points "
                 "at. Trash, not delete -- recoverable for 30 days.",
        "argv": [PY, "cleanup_link_repair_duplicates.py", "--apply"],
        "destructive": True,
        "confirm": "TRASH",
    },
    "undo_dry": {
        "label": "Undo (dry run)",
        "blurb": "Count exactly what a targeted undo would delete.",
        "argv": [PY, "undo_migration.py", "--dry-run"],
    },
    "undo": {
        "label": "Undo migration",
        "blurb": "Delete only what id_mapping records as migrated.",
        "argv": [PY, "undo_migration.py", "--yes"],
        "destructive": True,
        "confirm": "UNDO",
    },
    # A MOVED file is the only copy, so undo leaves it: this is its undo.
    "move_back_dry": {
        "label": "Move back (dry run)",
        "blurb": "Count, per user, the files a move run took to the target that would go back.",
        "argv": [PY, "move_back.py", "--dry-run"],
    },
    "move_back": {
        "label": "Move back",
        "blurb": "Put every file a move run took to the target back where it was on the "
                 "source -- the same file, its history, comments and sharing. Needs the "
                 "TARGET admin to let content leave its organisation; checked first.",
        "argv": [PY, "move_back.py", "--yes"],
        "destructive": True,
        "confirm": "MOVE BACK",
    },
    "resolve": {
        "label": "Resolve failures",
        "blurb": "Retry every FAILED item with the current code.",
        "argv": [PY, "resolve_failures.py"],
    },
    # There were no backups at all until this existed -- the only record of
    # what a migration moved was one SQLite file on one box, 5.7 GB of it
    # for a single account. VACUUM INTO rather than a copy, because a live
    # ledger has committed pages in the WAL the main file does not have yet.
    # audit_log records every attempt and nothing ever removed one. On the
    # live box one account's ledger reached 5.7 GB, ~99.5% of it SUCCESS
    # rows describing work id_mapping already proves happened -- on a disk
    # 67% full. The tool to collapse them has existed all along with no way
    # to run it.
    "audit_prune_dry": {
        "label": "Prune audit log (dry run)",
        "blurb": "How many SUCCESS rows could be collapsed into counts. "
                 "Only finished users, never a FAILED or SKIPPED row, and "
                 "the counts move to audit_rollup rather than being lost.",
        "argv": [PY, "audit_retention.py"],
    },
    "audit_prune": {
        "label": "Prune audit log",
        "blurb": "Collapse them, verify the counts still add up, then "
                 "reclaim the freed space to the filesystem.",
        "argv": [PY, "audit_retention.py", "--apply", "--vacuum"],
    },

    "backup_now": {
        "label": "Back up the ledgers",
        "blurb": "Consistent, verified copy of the control plane and every "
                 "account ledger. Safe to run mid-migration -- it takes a "
                 "read snapshot rather than copying the file underneath.",
        "argv": [PY, "backup_db.py"],
    },
    "backup_list": {
        "label": "List backups",
        "blurb": "What is on file, and how big.",
        "argv": [PY, "backup_db.py", "--list"],
    },

    # The Maintenance page has listed this in MAINTENANCE_KEYS since it was
    # written, and there was no ACTIONS entry to match -- the page renders
    # `actions[key] && <JobRunner .../>`, so the slot silently drew nothing.
    # A working repair tool, reachable only by SSH, behind a UI that already
    # believed it was offering it.
    "repair_modified_times_dry": {
        "label": "Repair Drive timestamps (dry run)",
        "blurb": "Count files whose target modifiedTime does not match the "
                 "source. Granting an ACL bumps modifiedTime, so data "
                 "migrated before that fix is stamped with the migration "
                 "date -- and neither a re-run nor a delta corrects it.",
        "argv": [PY, "repair_modified_times.py", "--dry-run"],
    },
    "repair_modified_times": {
        "label": "Repair Drive timestamps",
        "blurb": "Patch modifiedTime on the target to match the source. "
                 "Read-only against the source, touches nothing else, safe "
                 "to re-run.",
        "argv": [PY, "repair_modified_times.py"],
    },

    "backfill_drive": {
        "label": "Backfill: Drive done",
        "blurb": "Mark Drive complete on a ledger from before per-service "
                 "tracking existed. Only records what audit_log proves ran.",
        "argv": [PY, "main.py", "backfill-services", "--services", "drive"],
    },

    # -- phased migration: every phase, each reconciled against the tenants
    # directly rather than trusted from the ledger -----------------------
    "phased_count_only": {
        "label": "Reconcile (no migration)",
        "blurb": "Count both tenants and compare, without moving anything.",
        "argv": [PY, "phases.py", "--count-only"],
    },
    "phased_migrate": {
        "label": "Migrate: full scope",
        "blurb": "Drive, shared drives, Gmail, Calendar, Contacts, Tasks, "
                 "Chat — in that order, each reconciled before the next runs. "
                 "Chat/Contacts/Tasks follow the checkboxes above.",
        "argv": [PY, "phases.py", "--continue-on-gap"],
        "destructive": True,
        "confirm": "MIGRATE",
    },

    # -- Google's own Data Migration Service moves the mail. This drives the
    # Admin-console flow (dms_migrate handles all four steps) and then just
    # clicks Start import; Google does the copying server-side, so it does
    # NOT hold the one-heavy-job slot and runs in parallel with the engine
    # migration above. That parallelism is the whole reason mail is handed
    # off: mail is the only service behind Google's 3-writes/sec ceiling.
    "dms_import": {
        "label": "Start Google DMS mail import",
        "blurb": "Hand the mail to Google's Data Migration Service. Runs in "
                 "the browser against the Admin console, spends none of this "
                 "project's Gmail quota, and runs alongside the engine "
                 "migration. Run the full-scope migration with Gmail OFF "
                 "first, so nothing is copied twice.",
        # No --identities: dms_migrate builds the map from this account's own
        # ledger. The repo-root identities.csv it used to name is the seeder's
        # file for whichever tenants were seeded last -- on the live box, a
        # different account's target domain. --watch: wait for the source
        # admin's approval instead of stopping at Step 1. --until-done: then
        # wait for the import to finish and tally both tenants.
        "argv": [PY, "dms_migrate.py", "--apply", "--watch", "720",
                 "--until-done", "4320", "--timeout", "200"],
        "browser": True,        # needs DISPLAY + DWD creds
        "parallel": True,       # exempt from the one-heavy-job admission
        "destructive": True,
        "confirm": "DMS",
    },
    "dms_reconcile": {
        "label": "Record DMS deliveries",
        "blurb": "For the users you name: check each email owed to the DMS on the target (content and "
                 "labels) and record the ones found as delivered. Reads both mailboxes; changes no mail.",
        "argv": [PY, "dms_migrate.py", "--reconcile-only"],
        "parallel": True,
        "confirm": "RECORD",
    },
    "dms_wipe_dry": {
        "label": "Wipe DMS mail: dry run",
        "blurb": "Counts, for the users you name, the emails on the TARGET that the ledger does not map "
                 "(what the DMS imported). Deletes nothing.",
        "argv": [PY, "wipe_dms_mail.py"],
        "parallel": True,
        "confirm": "COUNT",
    },
    "dms_wipe": {
        "label": "Wipe DMS mail",
        "blurb": "PERMANENTLY deletes, for the users you name, the emails on the TARGET that the ledger does "
                 "not map (what the DMS imported); the engine's own copies stay. Sandbox targets only.",
        "argv": [PY, "wipe_dms_mail.py", "--apply"],
        "parallel": True,
        "destructive": True,
        "confirm": "WIPE",
    },
    "sniff": {
        "label": "Error sniffer (read-only)",
        "blurb": "Picks users by evidence (the biggest, the smallest, the deepest, those with open findings) "
                 "and, for each, reads every scope -- Drive, Gmail, Calendar, Contacts, Tasks -- to predict "
                 "what will fail, naming what the engine does about each. Writes nothing to either tenant.",
        "argv": [PY, "sniff.py"],
        "parallel": True,
    },
    "dms_metrics_refresh": {
        "label": "Refresh DMS metrics",
        "blurb": "Read the live import counters from the Admin console and "
                 "cache them for the UI. Read-only; safe to run any time.",
        "argv": [PY, "dms_migrate.py", "--status", "--timeout", "150"],
        "browser": True,
        "parallel": True,
    },

    # -- shared drives: tenant-wide, so not part of the per-user toggles --
    "shared_drives_inventory": {
        "label": "Shared drives: inventory",
        "blurb": "Count files per shared drive. Read-only.",
        "argv": [PY, "shared_drives.py", "--inventory", "--all-drives"],
    },
    "staging_drives_cleanup": {
        "label": "Shared drives: reclaim staging leftovers",
        "blurb": "Delete MIGRATION-STAGING-* drives the engine could not tear "
                 "down. A killed run never reaches its cleanup, and once the "
                 "user it staged for is deleted the drive has no living "
                 "member at all -- unreadable and undeletable by anyone. Only "
                 "verifiably empty ones are removed.",
        "argv": [PY, "shared_drives.py", "--cleanup-staging", "--apply"],
        "destructive": True,
        "confirm": "RECLAIM",
    },
    "shared_drives_migrate": {
        "label": "Shared drives: migrate",
        "blurb": "Create each shared drive on the target, restore membership "
                 "organizer-first, then copy its contents.",
        "argv": [PY, "shared_drives.py", "--migrate", "--all-drives"],
        "destructive": True,
        "confirm": "MIGRATE",
    },

    # -- per-file share access, verified one by one, not as a total -------
    "acl_audit": {
        "label": "Verify share access",
        "blurb": "Pairs every source file to the target file it became and "
                 "diffs the grant set. A total can reconcile while sharing "
                 "is wrong; this is the check that would catch it.",
        "argv": [PY, "acl_audit.py", "--json", "acl_audit.json"],
    },

    "verify_scopes_source": {
        "label": "Which scopes are actually authorised (source)",
        "blurb": "Mints a token per scope, one at a time, and says which the "
                 "Admin console really grants. A scope that is granted but "
                 "disabled by config, or requested but never authorised, is "
                 "invisible until something fails hours into a run.",
        "argv": [PY, "verify_scopes.py", "--tenant", "source"],
        "parallel": True,
    },
    "verify_scopes_target": {
        "label": "Which scopes are actually authorised (target)",
        "blurb": "The same probe against the target tenant. Requesting an "
                 "ungranted scope fails the whole token exchange, so one "
                 "missing grant takes down every service at once.",
        "argv": [PY, "verify_scopes.py", "--tenant", "target"],
        "parallel": True,
    },
    "inventory": {
        "label": "Count the source, per user",
        "blurb": "Everything each user holds before a byte moves. This is "
                 "what gives progress a real denominator -- without it "
                 "Verification shows Drive and Gmail as 0 of 0.",
        "argv": [PY, "inventory.py", "--json", "inventory.json"],
    },
    "verify_ledger": {
        "label": "Does the ledger still describe reality?",
        "blurb": "Internal consistency, not a tenant comparison: mappings "
                 "written before the target account existed, rows for users "
                 "no longer in the identity map, counts that disagree with "
                 "each other. Read-only.",
        "argv": [PY, "main.py", "verify-ledger"],
    },
    "external_shares_notify": {
        "label": "Draft the 'your files moved' emails",
        "blurb": "Composes one message per external collaborator listing "
                 "their new URLs, and prints them. Sends nothing -- these "
                 "reach people outside both tenants, so sending needs "
                 "--send and an explicit environment confirmation.",
        "argv": [PY, "external_shares.py", "--notify"],
    },

    "ui_check": {
        "label": "Check the UI tells the truth",
        "blurb": "Signs in and drives every page in the router, reconciles "
                 "the two servers' counts against the ledger, and confirms no "
                 "migrated message still links to a source file. Read-only. "
                 "Every one of these was found by hand first.",
        "argv": [PY, "ui_check.py", "--json", "ui_check.json"],
        "parallel": True,
    },

    "external_shares": {
        "label": "External collaborators",
        "blurb": "Who outside both tenants still holds access, and the new "
                 "URL for every file they hold. Their existing links point at "
                 "the source tenant and break when it is deleted -- grants "
                 "are created silently, so this is the only thing that tells "
                 "them where their files went.",
        "argv": [PY, "external_shares.py", "--json", "external_shares.json"],
    },

    # -- SSO: org-wide login configuration, so this stays manual on purpose.
    # MIGRATE_SSO must already be set in env.sh; this button does not set it,
    # unlike the per-user services above, because writing an SSO profile
    # changes how everyone signs in, including whoever is running this. --
    "reconnect_sheet": {
        "label": "App reconnect sheet",
        "blurb": "Who has to reconnect which apps after the move. Sign-in-"
                 "with-Google grants cannot be migrated -- no API creates "
                 "one -- so this is the checklist that replaces them.",
        "argv": [PY, "reconnect_pack.py"],
    },
    "third_party_scan": {
        "label": "Outside services (before the move)",
        "blurb": "Which outside services the source is tied to: the ones its DNS names, every app people "
                 "signed into with Google, and every app that uses Google as its login (from Google's audit "
                 "log, last 180 days). Read-only.",
        "argv": [PY, "third_party_scan.py", "--side", "source"],
    },
    "console_apps": {
        "label": "Admin console app lists",
        "blurb": "Signs in to the source's Admin console and reads the lists only it shows: apps that use Google "
                 "as their login, every app people allowed, apps the admin configured, and Marketplace apps. "
                 "Read-only; Google may ask the admin's phone to approve the sign-in.",
        "argv": [PY, "admin_console_apps.py", "--side", "source"],
    },
    "third_party_compare": {
        "label": "Apps not reconnected yet (after the move)",
        "blurb": "The same scan on the target, compared with the source's: who has not signed back into "
                 "which app. Run the before-scan first.",
        "argv": [PY, "third_party_scan.py", "--side", "target", "--compare"],
    },
    "reconnect_notices": {
        "label": "User notices to send",
        "blurb": "The message for each user: their apps, and the one thing "
                 "to do BEFORE the move -- be able to sign in without "
                 "Google, so a paid subscription stays reachable.",
        "argv": [PY, "reconnect_pack.py", "--notices"],
    },
    "remove_tenant_setup_dry": {
        "label": "Remove tenant setup (dry run)",
        "blurb": "What removing a tenant setup would destroy: its seeded "
                 "data, its Cloud project, its delegation grant and its "
                 "saved configuration. Writes nothing.",
        "argv": [PY, "remove_tenant_setup.py", "--side", "source",
                 "--keep-data", "--keep-setup"],
    },
    "cutover_readiness": {
        "label": "Cloud Identity cutover readiness",
        "blurb": "What survives downgrading the source to Cloud Identity and "
                 "what dies with the licences, counted against this tenant. "
                 "Reads only.",
        "argv": [PY, "cutover_readiness.py"],
    },
    "groups_inventory": {
        "label": "Group inventory",
        "blurb": "Source groups, member counts, and the target address each "
                 "would get. Reads only.",
        "argv": [PY, "groups_engine.py", "--inventory"],
    },
    "configuration_check": {
        "label": "Inspect groups and storage",
        "blurb": "Read both tenants' group metadata, aliases, member roles and settings; "
                 "retain exact reported storage bytes for mapped users. No tenant writes.",
        "argv": [PY, "workspace_configuration.py"],
    },
    "configuration_apply_groups": {
        "label": "Apply reviewed group configuration",
        "blurb": "Apply the fresh reviewed plan to TARGET groups, aliases, roles and settings, "
                 "then re-read both tenants. Can change who can access or post to groups. "
                 "No source writes, deletions, archive import or storage-policy changes.",
        "argv": [PY, "workspace_configuration.py", "--apply-groups"],
        "destructive": True,
        "confirm": "APPLY GROUP CONFIGURATION",
    },
    "groups_migrate_dry": {
        "label": "Migrate groups (dry run)",
        "blurb": "What would be created, without writing. Groups are the "
                 "permission model -- every ACL naming a group needs it to "
                 "exist on the target.",
        "argv": [PY, "groups_engine.py", "--dry-run"],
    },
    "groups_migrate": {
        "label": "Migrate groups",
        "blurb": "Create groups and members on the target. This legacy pass does not "
                 "copy group settings; use Inspect groups and storage to review configuration parity.",
        "argv": [PY, "groups_engine.py"],
        "confirm": "GROUPS",
    },
    "sso_inventory": {
        "label": "SSO: inventory",
        "blurb": "What's migratable (inbound SAML), what can only be listed "
                 "('Sign in with Google' grants), what can't (saved "
                 "passwords). Read-only.",
        "argv": [PY, "sso.py", "--inventory"],
    },
    "sso_migrate": {
        "label": "SSO: create profiles (unassigned)",
        "blurb": "Recreates each SAML profile on the target, unassigned. "
                 "Needs MIGRATE_SSO=true already set in env.sh — this button "
                 "will not set it for you.",
        "argv": [PY, "sso.py", "--migrate"],
        "destructive": True,
        "confirm": "SSO",
    },
    # Each of these was run by hand over SSH during a live migration, because
    # nothing in the product could start it.
    "separate_credentials": {
        "label": "Separate seed and migrate keys",
        "blurb": "Gives the seeder its own service account on the source, delegated "
                 "exactly what seeding needs, and narrows the migration's key to "
                 "exactly what a migration reads with. Unattended; up to 15 min.",
        "argv": [PY, "separate_credentials.py"],
    },
    "acl_reconcile_dry": {
        "label": "Sharing failures: which are still real (preview)",
        "blurb": "Reads each FAILED share on the target. One the target already "
                 "holds is listed as resolved; nothing is written.",
        "argv": [PY, "acl_reconcile.py", "--dry-run"],
    },
    "acl_reconcile": {
        "label": "Sharing failures: close the ones already done",
        "blurb": "Marks a FAILED share resolved when the target already holds "
                 "it. Changes the ledger only, never a file.",
        "argv": [PY, "acl_reconcile.py"],
    },
    "acl_repair_dry": {
        "label": "Re-apply missing shares (preview)",
        "blurb": "Lists the shares that genuinely never landed and would be "
                 "granted again. Nothing is written.",
        "argv": [PY, "acl_repair.py"],
    },
    "acl_repair": {
        "label": "Re-apply missing shares",
        "blurb": "Grants again every share that genuinely never landed, pass "
                 "after pass until nothing more settles.",
        "argv": [PY, "acl_repair.py", "--apply", "--until-settled"],
    },
    "syncacls": {
        "label": "Recreate sharing on migrated files",
        "blurb": "Re-applies each migrated file's own grants on the target. "
                 "Adds what is missing; removes nothing.",
        "argv": [PY, "main.py", "syncacls"],
    },
    "link_check": {
        "label": "Check Drive links survived",
        "blurb": "Reads the seeded documents on the target and reports every "
                 "link that still names a SOURCE file. Read-only.",
        "argv": [PY, "check_link_rewrite.py"],
    },
    "contract_probe": {
        "label": "Check Google's APIs still behave as assumed",
        "blurb": "Calls the real APIs, read-only, and compares what they "
                 "return with what the engine and its tests assume.",
        "argv": [PY, "contract_probe.py"],
    },
    "regression": {
        "label": "Regression set: four users, server-side + split",
        "blurb": "Migrates four sandbox users who between them carry every problem kind seen "
                 "live (Forms, bounce mail, twin comments, Sheets links, a plain control) into "
                 "NEW target accounts, the way a full run does, checks each one to one and lists "
                 "what got worse since the last run. Deletes nothing; uses four licences.",
        "argv": [PY, "regression.py"],
    },
    "ab_matrix": {
        "label": "Speed matrix: mail by DMS, split and engine",
        "blurb": "For ONE named user, migrates the same corpus three times -- Drive server-side, mail by the "
                 "DMS, by split and by the engine -- each into a brand-new target account (one licence per "
                 "arm; nothing is deleted), checks each one to one, and ranks the arms by errors, then speed. "
                 "The winner becomes the default for new runs.",
        "argv": [PY, "ab_transfer.py", "--mode", "server_side", "--mail-mode", "dms", "--mail-mode", "split",
                 "--mail-mode", "engine", "--fresh-targets", "--report", "logs/ab_results.md"],
        "browser": True,        # the DMS arm signs in to the Admin consoles
        "destructive": True,    # spends licences: the server asks for the typed words too
        "confirm": "NEW ACCOUNTS",
    },
    "ab_transfer": {
        "label": "A/B: server-side vs download/upload",
        "blurb": "Migrates the same corpus twice, once per transfer mode, "
                 "RESETTING THE TARGET between the two, and reports the "
                 "difference. Run it with nothing else touching the tenants.",
        "argv": [PY, "ab_transfer.py", "--report", "logs/ab_results.md"],
        "destructive": True,
        "confirm": "RESET TARGET",
    },
}

# ----------------------------------------------------------------------
# A seed job's numeric progress.
#
# seed_sandbox.py has no structured progress protocol -- it is a CLI script
# printing to stdout, not an API. The nav bar's progress figure has to come
# from somewhere, though, and this engine's own discipline (see
# webui_spa.py's module docstring) is to say plainly when a number is a
# proxy rather than inventing a false-precision one. This one is real, just
# derived: seed_sandbox.py always prints "Seeding N users in ..." once
# per run, and exactly one "done in" or "FAILED" line per user as it
# finishes -- both attempted-so-far, so a completed run always reaches
# 100%, and a straggler mid-run never overstates itself.
# ----------------------------------------------------------------------
_SEED_TOTAL_RE = re.compile(r"^Seeding (\d+) users? in\b")

# Deliberately NOT anchored at ^. print() is not atomic, so a seeder running
# 30 threads splices records onto each other's lines:
#
#   [seeduser115@...] starting (Engineering)  ! seeduser104@... FAILED: ...
#
# Live, 75 failures reached the transcript and an anchored pattern saw 17 of
# them; the bar read 8% on a run where nothing had succeeded. The seeder
# serializes its output now, but every transcript written before that still
# looks like this, and they are what the history reads back.
_SEED_DONE_RE = re.compile(r"\[[^\]]+\]\s+done in\b")
_SEED_FAILED_RE = re.compile(r"!\s+\S+\s+FAILED:")


# "[7/201] someone@example.com: 4292 messages deleted" -- any job that
# counts its own work this way gets a progress bar for free. Added for the
# seeder's reset, which prints nothing else a percentage could come from:
# _SEED_TOTAL_RE only matches the "Seeding N users" banner a seeding run
# prints, so a reset-only run sat at no progress at all for its whole life.
_COUNTER_RE = re.compile(r"\[(\d+)\s*/\s*(\d+)\]")


import webui_progress  # noqa: E402,F401
from webui_progress import (
    _pct,  # noqa: F401
    _current_phase,  # noqa: F401
    _counter_progress_pct,  # noqa: F401
    _seed_job_pct,  # noqa: F401
    _seed_progress_pct,  # noqa: F401
)  # noqa: E402


# Where a phase of work begins. A single job can run more than one --
# `reset && seed` is one process writing one transcript -- and a finished
# phase leaves its counters behind in it.
# SOURCE ACCESS opens every migrate/delta run (main._say_source_access): a run's
# output is appended to the job's one log file, so without it the "current phase"
# reached back into earlier runs -- live, an old "verify: [1/1] ... checked" made
# george's run read "100%, ETA 0s" with his Drive pass still copying.
# PASS i/n: an ordered migrate's own pass marker. Live, dharan.gov.np: the groups step's
# "[2/2] classroom_teachers@..." read as the whole run at 100% two minutes in.
_PHASE_START_RE = re.compile(r"^\s*(?:Seeding \d+ users? in\b"
                             r"|About to DELETE all\b|Mirror pass:|SOURCE ACCESS:|PASS \d+/\d+ "
                             r"|VERIFY START:|=== run started\b)")
# Inside a migrate/delta run, the per-user verifier's [done/total] is how far IT
# is, not the run: a user verified the moment one pass ends would put the bar at
# 100% with passes to go. (A verify job's own lines ARE its progress.)
_NOT_JOB_PROGRESS_RE = re.compile(r"^\s*verify:")


_CONTENT_STEPS_RE = re.compile(r"content: ([\d,]+) of ([\d,]+) steps")
_FILL_BYTES_RE = re.compile(r"([\d,.]+) GB uploaded of ([\d,.]+) GB planned"
                            r"(?:, ([\d,]+) of ([\d,]+) user\(s\) planned)?")


# ----------------------------------------------------------------------
# One job at a time, with its output buffered for streaming to the page.
# ----------------------------------------------------------------------
# How long Stop waits for a cooperative exit before saying so. Long
# enough for an engine to finish an in-flight item, short enough that the
# operator is not left staring at a spinner.
STOP_GRACE_SECONDS = 10.0


class Job:
    def __init__(self, account_id: int | None = None) -> None:
        self.account_id = account_id
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.name = ""
        self.lines: list[str] = []
        self.started = 0.0
        self.finished = 0.0
        self.rc: int | None = None
        self._on_finish: Callable[[int | None], None] | None = None
        # The HTTP request that launched this run ({"path", "body"}), kept so
        # the Jobs page can replay it: a retry is the same request again, so
        # every check the original went through runs again too.
        self.retry: dict | None = None
        self.reset_request_id: str | None = None
        # Set per run by start(); the on-disk transcript this job's output
        # is written to, and the thing that makes its output survive a
        # restart of this process. See start()'s own comment.
        self.log_path = ""
        self._log_offset = 0
        self._log_fh = None

    @property
    def running(self) -> bool:
        # Not `proc.poll() is None`: that flips the instant the child exits,
        # which is BEFORE _drain() has read the child's last output, set rc,
        # frozen `finished`, saved the result, or released the admission
        # slot. Every caller here waits for `not running` and then reads
        # exactly those -- so the old definition made all of them racy, and
        # two tests caught it (a finished job whose duration kept growing,
        # and an rc still reading None). rc is set once, by _drain, as the
        # final step, so it is the honest "this job is completely done"
        # signal.
        return self.proc is not None and self.rc is None

    def start(self, name: str, argv: list[str],
              env: dict | None = None, cwd: str | None = None,
              on_finish: Callable[[int | None], None] | None = None,
              retry: dict | None = None, reset_request_id: str | None = None) -> tuple[bool, str]:
        import account_isolation
        why = account_isolation.refusal(self.account_id, env)
        if why:
            return False, why
        with self.lock:
            if self.running:
                return False, f"{self.name} is still running"
            self.name, self.lines, self.rc = name, [], None
            self.retry = retry
            self.reset_request_id = reset_request_id
            self.started, self.finished = time.time(), 0.0
            # Only deploy_remote.py's caller passes this today -- it is how
            # deploy history learns the outcome of a job that runs detached
            # from the request that started it, without polling its own
            # poll loop just to catch the one moment rc stops being None.
            self._on_finish = on_finish
            env = dict(env or os.environ)
            env.setdefault("PYTHONUNBUFFERED", "1")
            # A FILE, not subprocess.PIPE. A pipe's read end is held only by
            # this process, and systemd's KillMode=process deliberately keeps
            # these children alive across a webui restart -- so every deploy
            # left a running job writing into a pipe whose only reader was
            # gone. Three separate real failures came out of that:
            #   * the job's entire transcript was unrecoverable after a
            #     restart, and _process_output_tail() silently fell back to
            #     an unrelated migration.log -- confirmed live, the UI streamed
            #     a THREE-DAY-OLD log from a different job as a running seed's
            #     "live" output;
            #   * once the 64KB pipe buffer filled with nobody draining it,
            #     the child would block forever on its next print();
            #   * a write to a pipe with no reader raises BrokenPipeError,
            #     which is the most likely explanation for the seed run that
            #     vanished mid-deploy earlier with no OOM and no result file.
            # A file has none of those properties, and it makes the on-disk
            # transcript the single source of truth that survives anything.
            self.log_path = job_log_path(self.account_id, name)
            self._log_offset = 0
            try:
                os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
                # A file of its own per run (start_run_log); log_path is the
                # pointer to it, so readers keep the one path they know.
                self._log_fh = open(start_run_log(self.account_id, name), "w", encoding="utf-8")
                try:
                    with open(os.path.join(HERE, 'DEPLOYED_COMMIT'), encoding='utf-8') as version_file:
                        version = version_file.read().strip()
                except OSError:
                    version = 'unknown'
                self._log_fh.write(json.dumps({'bitport_event': 1, 'kind': 'run_started',
                    'version': version, 'run_id': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                    'operation': name})+'\n')
                self._log_fh.flush()
            except OSError as exc:
                return False, f"could not open job log {self.log_path}: {exc}"
            try:
                self.proc = subprocess.Popen(
                    argv, stdout=self._log_fh, stderr=subprocess.STDOUT,
                    # A child must never block on a hidden interactive prompt:
                    # input() against the server's terminal hangs the job with
                    # no output, which reads as a stalled migration.
                    stdin=subprocess.DEVNULL,
                    env=job_admission.with_tuning(env),      # the tuning file, re-read at every launch (lesson 4)
                    cwd=cwd or os.path.dirname(os.path.abspath(__file__)),
                )
            except Exception as exc:  # noqa: BLE001
                self._log_fh.close()
                # `running` is (proc is not None and rc is None), so leaving
                # a previous run's proc object here would report this job as
                # permanently running after a failed launch.
                self.proc = None
                return False, str(exc)
            # Tell job_admission which process this admission is for.
            # Only api_server.py did this, so every job webui launches --
            # seed, reset target, reset drive ledger, wipe target, and every
            # ACTIONS button -- left pid NULL in active_jobs. is_live() reads
            # a pid-less row as dead once it is 120s old, so two minutes into
            # any seed the row was reaped and:
            #   * Running Now went blank while the seed was plainly running
            #   * MAX_CONCURRENT_TENANT_JOBS silently stopped applying, so a
            #     second heavy job could start on top of the first
            #   * job_supervisor never saw it, because it iterates the table
            # Confirmed live: a 32-minute seed, mid-run, with active_jobs [].
            try:
                job_admission.record_launch(self.account_id, name,
                                            self.proc.pid, argv, HERE)
            except Exception as exc:  # noqa: BLE001 - never fail a launch
                print(f"could not record pid for {name!r}: {exc}", flush=True)
            threading.Thread(target=self._drain, daemon=True).start()
            return True, "started"

    def _ingest_new_lines(self) -> None:
        """Append whatever the child has written since the last read.

        Offset-based rather than re-reading the file: a long migrate's log
        runs to megabytes, and this is called on a timer for as long as the
        job lives.
        """
        try:
            with open(self.log_path, encoding="utf-8", errors="replace") as fh:
                fh.seek(self._log_offset)
                chunk = fh.read()
                self._log_offset = fh.tell()
        except OSError:
            return
        if not chunk:
            return
        # A trailing partial line (the child is mid-write) is left for the
        # next pass rather than shown as a truncated line that then changes.
        if not chunk.endswith("\n"):
            keep = chunk.rfind("\n")
            if keep == -1:
                self._log_offset -= len(chunk.encode("utf-8", "replace"))
                return
            self._log_offset -= len(chunk[keep + 1:].encode("utf-8", "replace"))
            chunk = chunk[:keep + 1]
        with self.lock:
            for line in chunk.splitlines():
                if line.startswith('{"bitport_event": 1,'):
                    continue  # machine telemetry remains on disk; keep the readable transcript clear
                # FutureWarnings from the google libraries drown everything else.
                if "FutureWarning" in line or "warnings.warn" in line:
                    continue
                self.lines.append(line)
            if len(self.lines) > 4000:
                del self.lines[:len(self.lines) - 4000]

    def _drain(self) -> None:
        assert self.proc
        # wait(), not a poll-and-sleep loop: this returns the moment the
        # child exits, so `finished` is frozen at the real end time rather
        # than up to a tick late (which showed up as a completed job whose
        # reported duration kept growing). Nothing needs to be read on a
        # timer here -- snapshot() ingests from the log itself, so live
        # readers stay current without this thread doing anything.
        rc = self.proc.wait()
        # Before rc: `running` is derived from rc, and every caller that
        # waits for `not running` then immediately reads the output. Reading
        # the child's final lines first is what makes that safe.
        self._ingest_new_lines()
        try:
            self._log_fh.close()
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        self.finished = time.time()
        self.rc = rc
        self._save_result()
        if self._on_finish is not None:
            try:
                self._on_finish(self.rc)
            except Exception:  # noqa: BLE001
                # A broken history write must never take down the drain
                # thread -- the job itself already finished successfully or
                # not; losing its history entry is a lesser failure than
                # losing the ability to see that the job ran at all.
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)

    def stop(self, force: bool = False) -> str:
        with self.lock:
            if not self.running:
                return "nothing running"
            if force:
                # SIGKILL, for a child that took the interrupt and then hung
                # anyway. seed_sandbox's reset does exactly this: SIGINT
                # unwinds into ThreadPoolExecutor.__exit__, which joins
                # worker threads that are themselves blocked in a Google API
                # call, so the process sits in _wait_for_tstate_lock and the
                # UI reports "running" forever with no way to end it.
                #
                # Not the default, and never the first thing tried: the
                # engine's cooperative SIGINT commits state so a re-run
                # resumes cleanly, and killing instead of interrupting
                # throws that away.
                self.proc.kill()  # type: ignore[union-attr]
                return f"killed {self.name}"
            # SIGINT, not SIGKILL: the engine handles it cooperatively,
            # finishing in-flight items and committing state so a re-run
            # resumes cleanly.
            self.proc.send_signal(2)  # type: ignore[union-attr]
            proc, name = self.proc, self.name
        # Outside the lock: waiting on the child must not block snapshot(),
        # which the page polls every couple of seconds.
        #
        # And WAIT, rather than reporting success immediately. The force
        # branch above documents that this child can take the interrupt and
        # hang anyway -- seed_sandbox's reset unwinds into
        # ThreadPoolExecutor.__exit__ and joins workers blocked in a Google
        # API call. Live, Stop answered "interrupt sent" for a reset that
        # was still running thirty-six minutes later; a deploy then
        # restarted this process, the orphan outlived the Job object
        # tracking it, and a SECOND reset was admitted against the same
        # tenant. Two destructive jobs on one tenant is the exact thing the
        # one-heavy-job rule exists to prevent.
        deadline = time.time() + STOP_GRACE_SECONDS
        while time.time() < deadline:
            if proc.poll() is not None:
                return f"stopped {name}"
            time.sleep(0.25)
        return (f"interrupt sent to {name}, but it is STILL RUNNING after "
                f"{STOP_GRACE_SECONDS}s -- it is most likely joining worker "
                f"threads blocked in an API call. Press Stop again with "
                f"force to kill it.")

    def snapshot(self, since: int = 0) -> dict:
        # Pull in anything the child wrote since the last read, rather than
        # trusting the drain thread to have already done it. Two reasons,
        # and the second is the one that matters:
        #   * the drain thread ticks on a timer, so a poll landing between
        #     ticks would report output as missing that is already on disk;
        #   * `running` goes false the instant the process exits, which is
        #     BEFORE the drain thread's final pass -- so a caller that
        #     (correctly) stops polling once the job finishes could miss the
        #     last lines permanently, and those are usually the summary or
        #     the traceback, the part most worth seeing.
        # Called outside the lock below: _ingest_new_lines takes it itself,
        # and threading.Lock is not reentrant.
        if self.log_path:
            self._ingest_new_lines()
        # _job_progress() can open a sqlite connection (for migrate/delta/
        # discover's ledger-backed fraction) -- done after releasing the
        # lock below so a slow disk read never blocks start()/stop() for
        # every other request in flight.
        with self.lock:
            name, running, rc = self.name, self.running, self.rc
            elapsed = round((self.finished or time.time()) - self.started, 1) \
                if self.started else 0
            total = len(self.lines)
            lines = self.lines[since:]
            # Verification prints its own [done/total] user count. Keep the
            # whole current-run transcript for that parser even when the API
            # caller asks only for a delta of output lines (the nav bar does).
            all_lines = self.lines if name in ("seed", "verify") else None
        # Seed and verify print their own progress; migrate/delta/discover
        # read the ledger; other counting jobs use their own counters. Jobs
        # with no reliable source report None rather than a guessed number.
        # See _job_progress(). Percentage is still worth
        # showing after the job stops (a finished run's final 100%); an ETA
        # is not -- "time left" on a job that already ended is nonsense, so
        # that half is dropped the moment running goes false.
        pct, eta = _job_progress(name, all_lines or [], elapsed, self.account_id)
        if not running:
            eta = None
        return {
            "name": name,
            "running": running,
            "rc": rc,
            # Frozen at completion. Computing this live meant a finished
            # job's "duration" kept climbing with the clock -- an init-db
            # that took under a second was reported as "exit 0 · 105.1s",
            # which reads as a performance problem that does not exist.
            "elapsed": elapsed,
            "total": total,
            "lines": lines,
            "progressPct": pct,
            "etaSeconds": eta,
        }

    def _save_result(self) -> None:
        """Durable record of the last completed run of this job name, for
        this account. Job otherwise lives only in this process's memory --
        a redeploy or restart minutes (or seconds) after a seed/reset-
        target/deploy run finished loses the entire result with nothing to
        show for it, even though the run itself succeeded. Mirrors
        api_server.py's full_setup_start, which already writes its own
        result to logs/{account_id}/... for the same reason.

        Best-effort: a failed save must not take down the drain thread or
        hide the job's own outcome from /api/job, which already has it.
        """
        try:
            with self.lock:
                payload = {
                    "name": self.name, "rc": self.rc,
                    "started": self.started, "finished": self.finished,
                    "elapsed": round(self.finished - self.started, 1) if self.started else 0,
                    # Capped independently of the 4000-line in-memory trim --
                    # this file is read back in one GET, not streamed, so it
                    # stays well under what a browser tab wants to render.
                    "lines": self.lines[-2000:],
                    "retry": self.retry,
                }
                if self.reset_request_id is not None:
                    payload["reset_request_id"] = self.reset_request_id
            path = job_result_path(self.account_id, self.name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.replace(tmp, path)
            # ...and a second copy under a name no later run reuses. The
            # file above is keyed on the job NAME alone, so every seed
            # overwrote the previous seed: the page could show "the last
            # run of each thing" and nothing else. Wiping a tenant twice
            # left one row. Archives are what make it a history.
            stamp = int(payload["finished"] or time.time())
            arch = f"{path[:-len('.json')]}.{stamp}.json"
            with open(arch, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            prune_job_archives(os.path.dirname(path))
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)


import webui_jobs  # noqa: E402,F401
from webui_jobs import (
    job_result_path,  # noqa: F401
    job_log_path,  # noqa: F401
    start_run_log,  # noqa: F401
    prune_job_archives,  # noqa: F401
    completed_jobs,  # noqa: F401
    load_job_archive,  # noqa: F401
    load_job_result,  # noqa: F401
    get_job,  # noqa: F401
    queue_payload,  # noqa: F401
    _dms_metrics_payload,  # noqa: F401
    get_parallel_job,  # noqa: F401
)  # noqa: E402


# <stem>.<epoch seconds>.json -- one finished run. The stem itself never
# contains a dot (job_result_path collapses everything but [a-z0-9] to "_"),
# so this cannot mistake a job name for a timestamp.
ARCHIVE_RE = re.compile(r"^(?P<stem>[^.]+)\.(?P<ts>\d{9,})\.json$")

# Roughly a year of daily runs, bounded so a box that seeds every hour does
# not fill a disk with 2000-line transcripts nobody will read.
ARCHIVE_KEEP = 200


JOBS: dict[int | None, Job] = {}


JOB = get_job(None)

_PARALLEL_JOBS: dict = {}


DMS_METRICS_FILE = os.getenv("DMS_METRICS_FILE",
                             os.path.join(HERE, "dms_metrics.json"))


# --------------------------------------------------------------------------
# Launching heavy work: start it now, or stand it in line.
#
# Six endpoints had the same fifteen lines -- try_admit, 503 on refusal,
# start, release-if-start-refused -- and that 503 was the whole problem the
# queue exists to fix: a second account pressing Seed got "capacity is full,
# try again shortly" and a page showing nothing running, because the job
# filling the box belongs to someone else. Now the refusal enqueues.
# --------------------------------------------------------------------------


import webui_launch  # noqa: E402,F401
from webui_launch import (
    _account_email,  # noqa: F401
    _env_overlay,  # noqa: F401
    _job_finished,  # noqa: F401
    _queue_starter,  # noqa: F401
    launch_or_queue,  # noqa: F401
    _not_ready,  # noqa: F401
    _subscription_ok,  # noqa: F401
    _seed_ok,  # noqa: F401
)  # noqa: E402


# Which tenant the in-flight consent belongs to, so the callback knows.
_PENDING: dict[str, str] = {}

# ----------------------------------------------------------------------
# Processes started OUTSIDE this webui (over SSH, from the TUI, from cron...)
#
# The webui's own Job only ever sees the children it spawned itself, so an
# operator who kicked off a migrate from another shell watched "idle" no
# matter how much work was running. A live ps scan is the only honest way to
# notice processes that arrive and leave without ever passing through this
# process -- so it is done here, on every job poll. Migration subcommands of
# main.py, plus the standalone job scripts the webui itself can also launch
# (seed/reset/deploy), are the things worth surfacing as "active".
# ----------------------------------------------------------------------
# One definition, shared with fleet_agent.py: both scan the process table
# for the same jobs, and when they disagreed on the name Running Now showed
# a live migration as "--account-id".
_EXT_SCRIPTS = {"seed_sandbox.py": "seed", "reset_target.py": "reset target",
                "deploy_remote.py": "deploy", "verify.py": "verify",
                "resolve_failures.py": "resolve-failures",
                "phases.py": "phases",
                # Listed so it can be STOPPED: a whole-account user tally
                # counts every item on both tenants (~6 h for 300 users) and
                # holds the account's only job slot the whole time, and the
                # Stop endpoint refuses any pid this function does not list.
                "tally.py": "user-tally",
                # A DMS job waits hours for its approval and days for the
                # import, and outlives a webui restart -- after which nothing
                # listed it, so it could be neither seen nor stopped.
                "dms_migrate.py": "dms",
                # "Verify everything" reads every item on both tenants for hours;
                # after a restart it was running with no card and no Stop.
                "verify_sample.py": "verify",
                # The tenant's own one-to-one check: shared drives item by item.
                "tenant_verify.py": "verify-tenant"}
# Last-seen output tail per external pid, for the suffix-diff that turns the
# unbounded migration.log into the same "just the new lines" contract the
# webui-launched Job streams.
_EXT_TAIL_LEN: int = 2000


import webui_processes  # noqa: E402,F401
from webui_processes import (
    _process_output_tail,  # noqa: F401
    _external_processes,  # noqa: F401
    _discover_env,  # noqa: F401
    _external_stop_targets,  # noqa: F401
    stoppable_by,  # noqa: F401
    _reconcile_active_jobs,  # noqa: F401
    _external_job_snapshot,  # noqa: F401
    _job_snapshot,  # noqa: F401
)  # noqa: E402


_OWNED_JOB_NAMES = {"seed", "reset target", "reset drive ledger"}


# ----------------------------------------------------------------------
# OAuth: the flow a non-technical admin can actually complete.
# ----------------------------------------------------------------------
_FLOWS: dict[str, object] = {}


import webui_oauth  # noqa: E402,F401
from webui_oauth import (
    _oauth_config,  # noqa: F401
    oauth_status,  # noqa: F401
    oauth_begin,  # noqa: F401
    oauth_finish,  # noqa: F401
)  # noqa: E402


# Which action (if any) actually performs each wizard step. A step with no
# entry here is either manual or has no single command that completes it.
#
# Step 7 (seeding) is absent from ACTIONS but is *not* absent from the UI: it
# runs through /api/seed instead. ACTIONS entries are fixed argv with no
# per-request input, which is what makes them safe to fire from a button --
# and it is exactly the wrong shape for the seeder, which writes fabricated
# data into a live tenant and must be aimed by hand. /api/seed requires the
# source domain typed back before it will build a command.
STEP_ACTIONS: dict[int, list[str]] = {
    4: ["init_db", "init_db_auto"],
    5: ["preflight", "verify_scopes_source", "verify_scopes_target"],
    6: ["provision_dry", "provision"],
    7: ["check_seed_accounts", "check_seed_scopes"],
    8: ["discover", "inventory", "migrate_dry", "migrate"],
    9: ["verify", "report", "acl_audit", "resolve", "external_shares",
        "external_shares_notify", "ui_check", "verify_ledger"],
}


# ----------------------------------------------------------------------
# Typed input from the browser.
#
# The module contract above says the client can never cause an arbitrary
# command to run. Collecting a domain or a hostname does not weaken that: each
# value is matched against a strict pattern here and then placed into a fixed
# argv list, never concatenated into a shell string. A value that does not
# match is rejected outright rather than escaped -- there is no legitimate
# domain or username that these patterns exclude.
# ----------------------------------------------------------------------
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN_RE = re.compile(rf"^(?:{_LABEL}\.)+[a-z]{{2,63}}$", re.I)
_EMAIL_RE = re.compile(rf"^[a-z0-9._%+-]{{1,64}}@(?:{_LABEL}\.)+[a-z]{{2,63}}$", re.I)
_HOST_RE = re.compile(rf"^(?:{_LABEL}\.)*{_LABEL}$|^\d{{1,3}}(?:\.\d{{1,3}}){{3}}$", re.I)
_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$", re.I)

# The React SPA (Mission Control) builds to here via `npm run build`. Served
# under /app rather than at "/" because "/" is this file's own inline setup
# wizard -- an existing, working flow that must not be displaced by a build
# artifact that may not exist yet on a fresh checkout.
SPA_DIST_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "migration-webui", "dist")

ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "env.sh")
IDENTITIES_CSV_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "identities.csv")

# ----------------------------------------------------------------------
# Deploy history: every /api/deploy invocation, appended when it starts and
# updated in place when it finishes. Nothing tracked this before -- "did the
# last deploy to this VPS actually work, and what commit is running there
# now" had no answer except SSHing in and checking by hand. A flat JSON
# array (not migration.db) because a deploy can happen before that database
# exists at all, and this has nothing to do with migration state.
# ----------------------------------------------------------------------
DEPLOY_HISTORY_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "deploy_history.json")
_DEPLOY_HISTORY_LOCK = threading.Lock()
_MAX_DEPLOY_HISTORY = 100


import webui_deploy  # noqa: E402,F401
from webui_deploy import (
    load_deploy_history,  # noqa: F401
    _save_deploy_history,  # noqa: F401
    record_deploy_start,  # noqa: F401
    record_deploy_finish,  # noqa: F401
    _primary_ip,  # noqa: F401
    read_config,  # noqa: F401
    validate_config,  # noqa: F401
    read_deploy_config,  # noqa: F401
    validate_deploy_config,  # noqa: F401
    write_config_raw,  # noqa: F401
    write_config,  # noqa: F401
)  # noqa: E402


_CONFIG_FIELDS = (
    ("source_domain", "SOURCE_DOMAIN", _DOMAIN_RE, "a domain like c.example.com"),
    ("target_domain", "TARGET_DOMAIN", _DOMAIN_RE, "a domain like a.example.com"),
    ("source_admin", "SOURCE_ADMIN", _EMAIL_RE, "a super-admin address in the source domain"),
    ("target_admin", "TARGET_ADMIN", _EMAIL_RE, "a super-admin address in the target domain"),
)


_HOST_INFO_CACHE: dict | None = None


def host_info() -> dict:
    """
    Where this process is actually running -- the answer to "is this the
    VPS, or is this still my laptop?", found the hard way once already: a
    local seed run and a deployed VPS instance can both bind 127.0.0.1:8080
    and look identical in the browser, and nothing on screen said which one
    a given tab was talking to.

    `location` is the one field meant to answer that at a glance: a laptop's
    outbound interface is almost always a private/NAT'd address (RFC1918,
    or loopback), while a VPS's is a routable public IP -- so a public
    address is shown as itself (it names the actual VPS), and a private one
    is shown as "Local machine" (the address itself is not useful there;
    every laptop on a LAN has one and it means nothing to the operator).

    hostname + this file's own directory further identify the machine and
    the deployment; commit is best-effort (this is a git checkout locally,
    but a deploy_remote.py target is a plain rsync copy with no .git at all
    -- see its own module docstring for why, so an absent commit there is
    normal, not an error). Cached for the process's lifetime: none of this
    changes while it is running, so there is no reason to shell out to git
    or probe the network on every poll.
    """
    global _HOST_INFO_CACHE
    if _HOST_INFO_CACHE is not None:
        return _HOST_INFO_CACHE

    import ipaddress
    import socket

    code_dir = os.path.dirname(os.path.abspath(__file__))
    commit = ""
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                          cwd=code_dir, capture_output=True, text=True, timeout=3)
        if r.returncode == 0:
            commit = r.stdout.strip()
    except Exception:  # noqa: BLE001 - not a git checkout is a normal state
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)

    ip = _primary_ip()
    try:
        is_private = ipaddress.ip_address(ip).is_private
    except ValueError:
        is_private = True
    location = "Local machine" if is_private else ip

    _HOST_INFO_CACHE = {
        "hostname": socket.gethostname(),
        "ip": ip,
        "location": location,
        "code_path": code_dir,
        "commit": commit,
        "pid": os.getpid(),
    }
    return _HOST_INFO_CACHE


_DEPLOY_ENV_KEYS = {"host": "DEPLOY_HOST", "user": "DEPLOY_USER",
                    "port": "DEPLOY_PORT", "key": "DEPLOY_KEY",
                    "ui_port": "DEPLOY_UI_PORT"}


# ----------------------------------------------------------------------
# Credential upload
#
# The files themselves cannot be created by any API (see UPLOADS below), so
# the least this can do is take the file, check it is the right one, and put
# it in the right place with the right permissions. Getting those three things
# wrong by hand is most of the setup pain.
# ----------------------------------------------------------------------
MAX_UPLOAD = 256 * 1024          # these files are ~2-5 KB; anything larger is a mistake


import webui_credentials  # noqa: E402,F401
from webui_credentials import (
    _check_oauth_client,  # noqa: F401
    _check_sa_key,  # noqa: F401
    upload_credential,  # noqa: F401
    set_run_mode,  # noqa: F401
    set_auth_mode,  # noqa: F401
    inspect_credential,  # noqa: F401
    uploads_status,  # noqa: F401
    live_check,  # noqa: F401
)  # noqa: E402


UPLOADS: dict[str, dict] = {
    "oauth_client": {
        "path": lambda st: st.oauth_client_secrets,
        "check": _check_oauth_client,
        "label": "OAuth client ID",
    },
    "source_key": {
        "path": lambda st: st.source_sa_key,
        "check": _check_sa_key,
        "label": "source service-account key",
    },
    "target_key": {
        "path": lambda st: st.target_sa_key,
        "check": _check_sa_key,
        "label": "target service-account key",
    },
}


AUTH_MODES = {
    "key": {
        "label": "Service-account key",
        "blurb": "Two JSON key files. Migrates every user. The default.",
        "needs": ["source_key", "target_key"],
    },
    "impersonate": {
        "label": "Keyless (impersonation)",
        "blurb": "No files at all. Use when org policy blocks key downloads.",
        "needs": [],
    },
    "oauth": {
        "label": "Browser sign-in (OAuth)",
        "blurb": "An admin clicks Allow. Migrates only that admin's own account.",
        "needs": ["oauth_client"],
    },
}


# ----------------------------------------------------------------------
# Seeding
#
# This writes fabricated data into a live tenant, so it is the one action
# where the friction *is* the feature. The CLI protects itself three ways --
# SANDBOX_MODE=true, --confirm-domain matching SOURCE_DOMAIN exactly, and a
# PROTECTED_DOMAINS deny list. None of those are bypassed here: the browser
# has to supply the domain by typing it, and the server re-checks everything
# before building the command. The seeder then checks again for itself.
# ----------------------------------------------------------------------
SEED_SCALES = ("tiny", "small", "medium", "large", "huge")


import webui_seeding  # noqa: E402,F401
from webui_seeding import (
    _seedable_services,  # noqa: F401
    _seed_env,  # noqa: F401
    seed_argv,  # noqa: F401
    _user_args,  # noqa: F401
    reset_target_argv,  # noqa: F401
    wipe_target_argv,  # noqa: F401
    wipe_source_argv,  # noqa: F401
    resolve_target_account,  # noqa: F401
    reset_drive_ledger_argv,  # noqa: F401
    gcloud_env,  # noqa: F401
    seed_scopes_payload,  # noqa: F401
    dwd_payload,  # noqa: F401
    _widen_to_required,  # noqa: F401
    scope_diagnosis,  # noqa: F401
)  # noqa: E402


# ----------------------------------------------------------------------
# Status snapshots
#
# Detecting step 5 means running a real preflight -- minting a token per user
# against both tenants. On a five-user pair that measured **9.5 seconds**, and
# the page was polling every 6, so requests piled up faster than they
# completed: concurrent preflight subprocesses on a 2-core VPS, and any poll
# that errored under the load replaced the whole panel with an error box,
# taking whatever was half-typed in the form with it.
#
# So the poll never computes. A background thread recomputes on a slow cycle
# and every request returns the latest finished snapshot immediately.
# Delegation does not change second to second; a stale-by-30s answer is worth
# far more than a UI that stalls.
# ----------------------------------------------------------------------
STATUS_TTL = 30.0

# Keyed by account, because the snapshot describes one tenant's ledger and
# this process serves every tenant. A single shared entry meant whoever
# polled first was answered to everyone else for the next thirty seconds
# -- the same fault the websocket hub had when it was a bare set of
# sockets. None is the key for the operator's own env.sh ledger, which is
# what the SSH-tunnel path has always read.
_snaps: dict = {}
_snap_lock = threading.Lock()
_snap_busy: set = set()


import webui_status  # noqa: E402,F401
from webui_status import (
    _compute_status,  # noqa: F401
    _refresh_snapshot,  # noqa: F401
    check_step,  # noqa: F401
    _invalidate_all,  # noqa: F401
    invalidate_status,  # noqa: F401
    status_payload,  # noqa: F401
)  # noqa: E402


# ----------------------------------------------------------------------
# Cache for the SPA reads that scan the ledger.
#
# Measured against a live 200k-row audit_log, per full dashboard refresh:
#
#     spa_stages_payload        2018 ms
#     spa_users_payload         1263 ms
#     spa_metrics_payload        805 ms
#     snapshot_payload           788 ms
#     spa_verification_payload   783 ms
#                                ------
#                                5.7 s of CPU
#
# useMigration.ts polls every 4000 ms. One open dashboard tab therefore
# asked for more CPU than the box has, and took it from the migration it
# was displaying: webui.py held 43% of a 2-core VPS during a live run, and
# closing the browser returned ~13% throughput to the migration.
#
# A UI whose job is to show progress must not be a meaningful cost to that
# progress. Same shape as the status snapshot above: serve what we have,
# refresh behind it, never block a request on a scan.
# ----------------------------------------------------------------------
SPA_TTL = float(os.getenv("SPA_CACHE_TTL", "15"))

# The 15s above was sized against a 200k-row audit_log. The scans grow with
# the ledger and that number did not: at 1.73M rows (live, account 3) one
# open tab held webui.py at ~92% of a core, the 2-vCPU box at 0% idle and the
# migration at ~72%; closing every tab took webui to ~0%, the box to 42% idle
# and the migration to ~107% within one 15s sample. So a refresh now waits
# SPA_COST_MULTIPLE times its own last measured cost as well: seven payloads
# refreshing independently then cost at most ~7/30 of a core however big the
# ledger gets, and a cheap payload still refreshes every SPA_TTL.
# ponytail: bounds the cost, does not reduce it -- the real fix is scans that
# do not grow with audit_log (incremental counts), if staleness ever matters.
SPA_COST_MULTIPLE = float(os.getenv("SPA_COST_MULTIPLE", "30"))

_spa_cache: dict = {}
_spa_lock = threading.Lock()
_spa_busy: set = set()

# A payload built only from the ledger and the job's start and end still stands while
# those are unchanged, so a due refresh re-dates it instead of rebuilding it: an open tab
# on a finished migration rebuilt the same answers at ~17% of a core (measured on the box,
# 2026-10-10, 1.46M audit_log rows). SPA_MAX_STALE bounds what the stamp cannot see -- a
# settings change, the age of the share audit the verification panel shows.
SPA_MAX_STALE = float(os.getenv("SPA_MAX_STALE", "300"))


import webui_cache  # noqa: E402,F401
from webui_cache import (
    _stamp,  # noqa: F401
    _cached_payload,  # noqa: F401
    invalidate_spa_cache,  # noqa: F401
    _RUN_MODES,  # noqa: F401
    _status_uncached,  # noqa: F401
)  # noqa: E402


# ----------------------------------------------------------------------
# Operator dashboard — the same data the TUI reads, served to the page.
# migration.db is opened read-only (mode=ro), exactly like tui.py does.
# The only mutation state here is the launch toggles below.
# ----------------------------------------------------------------------

# dry-run + which services "Migrate"/"Delta" run. Mirrors the TUI's
# d/t/s keys so the web buttons behave identically to the keyboard.
#
# contacts/tasks off by default like chat: each widens the OAuth grant, and a
# scope the Admin Console has not authorised fails every call outright, so
# enabling one must be a deliberate click, never a default.
_RUN_STATE: dict = {
    "dry_run": False,
    # Every per-user service on, Chat included: full scope by default
    # (fidelity.py). A pass the tenant cannot grant is switched off at run
    # time, by name -- never by a default nobody changed.
    "services": {"drive": True, "gmail": True, "calendar": True,
                "chat": True, "contacts": True, "tasks": True},
    # Who carries the mail: this engine, or Google's Data Migration Service.
    #
    # One setting rather than two toggles, because the two independent ones
    # had two wrong states and no way to see you were in either. Both on
    # copies every message twice; both off migrates no mail while reporting
    # a clean run. And mail is the slice that matters -- 349,560 of 593,816
    # items on the last full run, behind a 3/sec/account write ceiling
    # Google states is not adjustable, so the engine is the slow path by
    # construction.
    #
    # Live evidence of the footgun: DMS ran after the engine had already
    # inserted the mail, discovered 288,219 messages, and skipped 270,264 of
    # them as already present. Correct behaviour, and a wasted pass.
    # "engine"  this engine carries all mail (rewrites links, 3/sec ceiling)
    # "dms"     Google carries all mail (fast, no link rewriting possible)
    # "split"   engine inserts only link-bearing mail, DMS moves the rest and
    #           dedupes on Message-ID. Keeps the rewrite on the messages that
    #           need it while paying the insert ceiling on ~8% of the corpus.
    "mail_transport": "engine",          # "engine" | "dms" | "split"
    # How far back a delta pass looks, in days. Two was hardcoded, and two
    # is wrong for anything but a same-day catch-up: Gmail's newer_than
    # filters on the message's own date, not when it arrived, so backdated
    # mail is invisible to it. Seeded mail is backdated up to 2000 days, so
    # a delta saw 4 of 113 new messages and reported success -- and `migrate`
    # refuses a user already marked DONE, which left no way at all to migrate
    # new content into an existing user from the UI.
    "delta_days": 2,
    # Limit a run to named source users. Empty means every mapped user,
    # which is the right default for a real migration and the wrong one for
    # checking a change: on this tenant that is 200 users and roughly six
    # days, so without this the UI cannot exercise a migration at all --
    # exactly the gap the seed form had.
    "users": "",
    # Repoint Drive links inside migrated mail at the copies on the target.
    # A launch toggle rather than an env-only setting because it is a
    # per-run decision with a real trade -- it rewrites message bodies,
    # which invalidates their DKIM signatures -- and because a feature that
    # cannot be switched on from the product cannot be checked from it
    # either. Off by default: the engine refuses to start a mail pass with
    # this on before Drive has run, so leaving it on by accident would turn
    # a mail-only migration into a hard failure.
    # True, matching Settings.rewrite_drive_links -- see its comment. The
    # default that does nothing was the one that lost data.
    "rewrite_drive_links": True,
    # Repair pass for mail migrated before rewriting was on. Destructive
    # (trashes the old target copy) and needs rewriting on to do anything,
    # so it stays off and per-run rather than becoming a default.
    "redo_unrewritten_links": False,
}

# Actions whose argv follow the launch toggles (everything else uses its
# fixed ACTIONS argv verbatim).
_LAUNCH_KEYS = ("migrate", "delta")

# The order phases.py runs them in, filtered to the ones that have a toggle.
PHASE_ORDER = ("drive", "gmail", "calendar", "contacts", "tasks", "chat")

# Actions that read the toggles through the environment rather than argv.
# main.py's migrate/delta infer MIGRATE_CHAT/CONTACTS/TASKS from --services,
# so a checkbox reaches them through _action_argv above. phases.py does not:
# its per-phase gate reads those settings straight from the environment
# regardless of --phase, so a toggle only reaches it if this run explicitly
# sets or clears the variable -- otherwise a MIGRATE_CHAT=true left in env.sh
# from an earlier session would run Chat with no visible checkbox for it.
_PHASE_GATED_ACTIONS = ("phased_migrate", "phased_count_only")


# Which ledger item types prove a service ran. Mirrors main.py's
# _SERVICE_ITEMS -- the same question asked for the same reason.
_SERVICE_ITEMS = {
    "chat": ("space", "chat_message"),
    "contacts": ("contact", "contact_group"),
    "tasks": ("task", "task_list"),
}


import webui_dashboard  # noqa: E402,F401
from webui_dashboard import (
    _services_in_ledger,  # noqa: F401
    _service_env,  # noqa: F401
    _db_conn,  # noqa: F401
    _serialize_snapshot,  # noqa: F401
    snapshot_payload,  # noqa: F401
    identities_payload,  # noqa: F401
    next_actions_payload,  # noqa: F401
    licences_payload,  # noqa: F401
    storage_summary_payload,  # noqa: F401
    licence_preflight,  # noqa: F401
    save_identity_pair,  # noqa: F401
    read_identity_csv_domains_safe,  # noqa: F401
    spa_users_payload,  # noqa: F401
    _ledger_progress_fraction,  # noqa: F401
    _users_progress_fraction,  # noqa: F401
    _ledger_progress_fraction_uncached,  # noqa: F401
    _ledger_eta,  # noqa: F401
    _job_progress,  # noqa: F401
    _job_activity_entry,  # noqa: F401
    spa_activity_payload,  # noqa: F401
    spa_metrics_payload,  # noqa: F401
    spa_stages_payload,  # noqa: F401
    spa_shared_drives_payload,  # noqa: F401
    spa_verification_payload,  # noqa: F401
    spa_report_payload,  # noqa: F401
    scope_payload,  # noqa: F401
    _human_bytes,  # noqa: F401
    available_job_logs,  # noqa: F401
    job_pids,  # noqa: F401
    host_busy,  # noqa: F401
    deploy_status,  # noqa: F401
    _search_log,  # noqa: F401
    logs_payload,  # noqa: F401
)  # noqa: E402


_LEDGER_SEEN: dict = {}


LOG_MATCH_CAP = 300


# ----------------------------------------------------------------------
# Groq "active log" — a live diagnostic panel for benchmarking and error
# reporting.
#
# The migration's own log tail answers "what happened", but reading 600
# lines of it to answer "is it going OK, and if not why" is exactly the
# chore an LLM is good at. This exposes a narrow seam for that: the key is
# stored in env.sh like every other setting (case-preserved — the API key
# is not a domain to lowercase), and the panel sends the current log tail
# plus the run's headline metrics to Groq and renders the summary back.
# Nothing here runs commands and nothing the browser sends is executed.
# ----------------------------------------------------------------------
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")


import webui_diagnostics  # noqa: E402,F401
from webui_diagnostics import (
    groq_api_key,  # noqa: F401
    save_groq_key,  # noqa: F401
    _groq_analyze_log,  # noqa: F401
    _groq_run_summary,  # noqa: F401
    _save_run_state,  # noqa: F401
    _load_run_state,  # noqa: F401
    set_toggles,  # noqa: F401
    _account_env,  # noqa: F401
    _dms_pilot_argv,  # noqa: F401
    _ab_matrix_argv,  # noqa: F401
    _dms_env,  # noqa: F401
    _phase_argv,  # noqa: F401
    _action_argv,  # noqa: F401
    _launch_env,  # noqa: F401
)  # noqa: E402


# Where the launch toggles live between restarts. They were in memory only,
# which was fine when they meant "dry run" and "which services" and a restart
# losing them was survivable. It stopped being fine once they decide who
# carries the mail: a deploy silently moved the migration back to the engine
# path, and nothing on the page said the choice had been undone.
_RUN_STATE_PATH = os.path.join(os.path.dirname(ENV_PATH), "run_state.json")


DWD_ENV_FILE = os.getenv("BITPORT_DWD_ENV", "/etc/bitport/dwd.env")


DMS_PILOT_MAX_USERS = 5


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str, cache: str = "no-store") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # This UI drives a migration; nothing about it should be cached -- except the
        # SPA's hashed asset files, whose names change whenever their contents do.
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _on_screen(self) -> int | None:
        """The account every read on this page is about.

        One resolver rather than one per route: /api/status and
        /api/spa/users render on the same screen -- Mission Control's
        header came from one and its "11 users tracked" from the other,
        and they named different tenants.
        """
        return account_context.in_context(*self._caller(), self._chosen())

    def _asked_migration(self) -> str:
        """The migration the browser chose (api_server.operator reads the same)."""
        from urllib.parse import parse_qs, urlparse
        return ((self.headers.get("X-Bitport-Migration") or "").strip()
                or (parse_qs(urlparse(self.path).query).get("bp_migration") or [""])[0].strip())

    def _chosen(self) -> bool:
        asked = self._asked_migration()
        return bool(asked) and str(self._account_id()) == asked

    def _login_superadmin(self, login: int | None) -> bool:
        try:
            account = accounts_auth.get_account(login) if login is not None else None
        except sqlite3.Error as exc:
            # The safe reading of an unclear elevation is "not elevated".
            log.warning("cannot read account %s: %r", login, exc)
            return False
        return bool(account and account.get("is_superadmin"))

    def _caller(self) -> tuple[int | None, bool]:
        """(account, is_superadmin) -- what account_context.in_context needs.

        Resolved from the same cookie as _account_id, plus the one extra
        fact that decides whether a nav click means "my migration" or "the
        migration that is running".
        """
        login = self._login_id()
        if login is None:
            return None, False
        # Elevation is the LOGIN's; the account is the migration it is looking at.
        return self._account_id(), self._login_superadmin(login)

    # The page shells and Google's OAuth redirect. Everything else this
    # server exposes reads or writes one tenant's data.
    _PUBLIC_PATHS = frozenset({"/", "/app", "/app/", "/console", "/console/",
                               "/oauth/callback"})

    def _is_public(self, path: str) -> bool:
        return path in self._PUBLIC_PATHS or path.startswith("/app/")

    def _authorised(self) -> bool:
        """The same rule api_server.require_reader applies, on this server.

        That fix closed exactly this hole on port 8090 -- with no cookie and
        no header, /api/v2/failures was returning user email addresses and
        Drive file ids to the public internet -- and it never reached the
        stdlib server on 8080, which serves the same class of data through
        /api/spa/*, /api/config and /api/status. Confirmed live before this
        change: an unauthenticated GET of /api/spa/users returned a real
        customer's user list, and /api/run would start an action for anyone
        who asked, destructive ones included.

        _account_id() returning None was being read as "the legacy
        single-operator path" and handed the box's own default tenant. That
        was a safe default when one operator ran one box; with client
        accounts on a public host it means every visitor is that operator.

        The X-Operator claim is honoured on the same terms api_server sets:
        only alongside a matching BITPORT_OPERATOR_TOKEN, and never when
        that is unset, so a host that has not configured it cannot be talked
        into trusting a header.
        """
        if self._account_id() is not None:
            return True
        name = (self.headers.get("X-Operator") or "").strip()
        token = self.headers.get("X-Operator-Token") or ""
        expected = os.getenv("BITPORT_OPERATOR_TOKEN", "")
        return bool(name and expected
                    and hmac.compare_digest(token, expected))

    # What acts on the box itself -- its own tenant (env.sh, keys/, oauth/), its settings,
    # its deploy target -- or reads every account's logs. Signing in was all these asked,
    # so a client account could deploy this box, every tenant's keys with it, to a host of
    # its choosing.
    _SUPERADMIN_ONLY = frozenset({
        "POST /api/deploy", "POST /api/deploy_config", "GET /api/deploy_history",
        "GET /api/deploy_status", "POST /api/upload", "POST /api/groq", "GET /api/groq",
        "POST /api/groq_log", "GET /api/logs", "POST /api/oauth/begin",
        "POST /api/oauth/disconnect", "GET /api/oauth/status", "POST /api/runmode",
        "POST /api/authmode", "POST /api/toggles", "POST /api/identities/save",
        "POST /api/check", "POST /api/checkstep", "POST /api/check_dwd",
        "POST /api/scope_diagnosis", "POST /api/dwd/automate", "GET /api/dms_metrics",
        "POST /api/host/restart", "GET /api/host/services", "GET /api/host/proc",
        "GET /api/host/stack",
    })

    def _may(self, verb: str, path: str) -> bool:
        """False, having answered 403, when the route is the box's and the caller is not
        a superadmin."""
        if f"{verb} {path}" not in self._SUPERADMIN_ONLY or self._caller()[1]:
            return True
        self._json({"ok": False, "msg": "superadmin only",
                    "error": "superadmin only: this acts on the server itself, not on "
                             "your migration"}, 403)
        return False

    def _deny(self) -> None:
        self._json({"ok": False, "error": "sign in required"}, 401)

    def _account_id(self) -> int | None:
        """The migration this request is about: the login's own, or one it may open
        that the browser chose. Every route scopes by this."""
        login = self._login_id()
        if login is None:
            return None
        return accounts_auth.pick_migration(login, self._login_superadmin(login),
                                            self._asked_migration())

    def _login_id(self) -> int | None:
        """None for the legacy path (no cookie, or one that doesn't resolve
        -- same handling api_server.py's operator() dependency gives an
        absent/invalid bp_session). Stdlib http.cookies rather than a hand
        rolled split on ';', for the same reason api_server.py leans on
        FastAPI's Cookie() instead of parsing the header itself: cookie
        syntax has enough edge cases (quoting, extra attributes) that a
        one-line split silently mis-parses some of them."""
        import http.cookies

        raw = self.headers.get("Cookie")
        if not raw:
            return None
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(raw)
        except http.cookies.CookieError:
            return None
        morsel = jar.get("bp_session")
        if morsel is None:
            return None
        return accounts_auth.resolve_session(morsel.value)

    _ASSET_CTYPES = {
        ".js": "application/javascript", ".css": "text/css",
        ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
        ".json": "application/json", ".woff2": "font/woff2",
    }

    def _serve_console(self) -> None:
        """The alternative console at /console.

        A single self-contained file, deliberately: it is meant to be
        compared against the React SPA at /app and possibly replace it, and
        that comparison is only honest if adopting it costs nothing and
        dropping it breaks nothing. No build step, no bundle, no shared
        components -- /app is untouched whatever happens to this.
        """
        page = os.path.join(HERE, "console.html")
        if not os.path.isfile(page):
            self._send(404, b"console.html not found", "text/plain; charset=utf-8")
            return
        with open(page, "rb") as f:
            self._send(200, f.read(), "text/html; charset=utf-8")

    def _serve_spa_index(self) -> None:
        index = os.path.join(SPA_DIST_DIR, "index.html")
        if not os.path.isfile(index):
            self._send(404, b"migration-webui not built -- run "
                             b"'npm run build' in migration-webui/ first",
                       "text/plain; charset=utf-8")
            return
        with open(index, "rb") as f:
            self._send(200, f.read(), "text/html; charset=utf-8")

    def _serve_spa_asset(self, path: str) -> None:
        # path looks like "/app/assets/index-XXXX.js" -- strip the "/app"
        # prefix the SPA is mounted under, then resolve strictly inside
        # SPA_DIST_DIR so ".." can never escape it onto the rest of the
        # filesystem this process can read (it holds tenant credentials).
        rel = path[len("/app/"):]
        target = os.path.normpath(os.path.join(SPA_DIST_DIR, rel))
        if os.path.commonpath([target, SPA_DIST_DIR]) != SPA_DIST_DIR or not os.path.isfile(target):
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        ext = os.path.splitext(target)[1]
        ctype = self._ASSET_CTYPES.get(ext, "application/octet-stream")
        with open(target, "rb") as f:
            self._send(200, f.read(), ctype, cache="public, max-age=31536000, immutable")

    # -- crash containment ---------------------------------------------------
    #
    # An unhandled exception in a handler used to escape into
    # socketserver, which closes the connection without writing anything.
    # Caddy then returns a bare 502 with no body, and the browser reports
    # "Unexpected end of JSON input" -- a message that names the symptom
    # and nothing else. That is what a live UnboundLocalError in the wipe
    # handler looked like from the UI: a dialog with a parse error in it
    # and no way to tell what had actually gone wrong.
    #
    # The traceback still goes to the log, unchanged. What is added is that
    # the caller is told, in the shape every other response here uses.
    def _guard(self, fn, label: str) -> None:
        try:
            fn()
        except (BrokenPipeError, ConnectionResetError):
            # The client went away mid-response. Nothing to report to.
            raise
        except Exception as exc:                       # noqa: BLE001
            traceback.print_exc()
            try:
                self._json({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"[:300],
                            "where": label}, 500)
            except Exception:                          # noqa: BLE001
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)  # response already begun

    def do_GET(self) -> None:
        self._guard(self._do_GET, "GET " + self.path.split("?")[0])

    def do_POST(self) -> None:
        self._guard(self._do_POST, "POST " + self.path.split("?")[0])

    def _do_GET(self) -> None:
        path = self.path.split("?")[0]
        query = urllib.parse.parse_qs(self.path.partition("?")[2])
        if not self._is_public(path) and not self._authorised():
            self._deny()
            return
        if not self._may("GET", path):
            return
        if path == "/":
            # Bitport (the SPA at /app) is the only UI now. This used to
            # 302 here and also serve an inline dashboard at /legacy from
            # before accounts, login, and the SaaS pivot existed -- Quick
            # Setup + Seed Wizard in the SPA cover that flow now, and the
            # legacy dashboard (PAGE) has been deleted outright rather than
            # kept around as a fallback nobody was using.
            self.send_response(302)
            self.send_header("Location", "/app")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/api/status":
            self._json(status_payload(self._on_screen()))
        elif path == "/api/version":
            self._json({"commit": DEPLOYED_COMMIT})

        elif path == "/api/actions":
            self._json({k: {"label": v["label"], "blurb": v["blurb"],
                            "destructive": v.get("destructive", False),
                            "confirm": v.get("confirm", "")}
                        for k, v in ACTIONS.items()})
        elif path == "/api/snapshot":
            self._json(_cached_payload("snapshot_payload", snapshot_payload, self._on_screen()))
        elif path == "/api/spa/users":
            self._json(_cached_payload("spa_users_payload", spa_users_payload, self._on_screen(), stable=True))
        elif path == "/api/spa/activity":
            self._json(spa_activity_payload(self._on_screen()))
        elif path == "/api/spa/metrics":
            self._json(_cached_payload("spa_metrics_payload", spa_metrics_payload, self._on_screen()))
        elif path == "/api/spa/stages":
            self._json(_cached_payload("spa_stages_payload", spa_stages_payload, self._on_screen(), stable=True))
        elif path == "/api/spa/verification":
            self._json(_cached_payload("spa_verification_payload", spa_verification_payload, self._on_screen(),
                                       stable=True))
        elif path == "/api/spa/shared_drives":
            self._json(_cached_payload("spa_shared_drives_payload",
                                       spa_shared_drives_payload, self._on_screen(), stable=True))
        elif path == "/api/spa/report":
            self._json(_cached_payload("spa_report_payload", spa_report_payload, self._on_screen(), stable=True))
        elif path == "/api/toggles":
            # Readable, not only settable. set_toggles returns the state,
            # but a UI that can only POST has to mutate something to find
            # out what it is -- so the switches rendered from whatever the
            # page happened to assume rather than from the server.
            self._json({"ok": True, "toggles": dict(_RUN_STATE)})
        elif path == "/api/scope":
            self._json(scope_payload(self._on_screen()))
        elif path == "/api/logs":
            self._json(logs_payload(query.get("job", [""])[0],
                                    query.get("account", [""])[0],
                                    query.get("q", [""])[0]))
        elif path in ("/api/host/services", "/api/host/proc", "/api/host/stack"):
            # The host itself, every tenant's jobs on it: superadmin only.
            if not self._caller()[1]:
                self._json({"ok": False, "msg": "superadmin only"}, 403)
                return
            import host_ops
            if path == "/api/host/services":
                self._json({"ok": True, **host_ops.services(), "busy": host_busy()})
                return
            try:
                pid = int(query.get("pid", [""])[0])
            except ValueError:
                self._json({"ok": False, "msg": "pid must be a number"}, 400)
                return
            if pid not in job_pids():
                self._json({"ok": False, "msg": f"{pid} is not a running job"}, 404)
                return
            if path == "/api/host/proc":
                stats = host_ops.process_stats(pid)
                self._json({"ok": bool(stats), **(stats or {"msg": "it has exited"})})
            else:
                self._json({"ok": True, "pid": pid, "dump": host_ops.stack_dump(pid)})
        elif path == "/api/groq":
            # The panel needs to know whether a key is saved (masked) so it
            # can prompt to enter one, without ever round-tripping the real
            # key back to the browser.
            key = groq_api_key()
            self._json({
                "configured": bool(key),
                "key": (key[:4] + "\u2022" * 12) if key else "",
                "model": GROQ_MODEL,
            })
        elif path == "/api/oauth/status":
            self._json(oauth_status())
        elif path == "/api/seed-scopes":
            self._json(seed_scopes_payload())
        elif path == "/api/dwd":
            self._json(dwd_payload(self._on_screen()))
        elif path == "/api/next":
            self._json(next_actions_payload(self._on_screen()))
        elif path == "/api/licences":
            self._json(licences_payload(
                (query.get("side", ["target"])[0] or "target"), self._on_screen()))
        elif path == "/api/storage_summary":
            aid, scope_err = resolve_target_account(
                self._account_id(), query.get("account", [""])[0] or None)
            if scope_err:
                self._json({"error": scope_err}, 403)
                return
            self._json(storage_summary_payload(aid))
        elif path == "/api/configuration-report":
            # Saved evidence only. A UI poll must never launch Google API scans.
            from workspace_configuration import load_report
            from config import Settings as _S
            aid, scope_err = resolve_target_account(
                self._account_id(), query.get("account", [""])[0] or self._on_screen())
            if scope_err:
                self._json({"error": scope_err}, 403)
                return
            try:
                st = _S(account_id=aid) if aid else _S()
                self._json({"report": load_report(st)})
            except (OSError, ValueError) as exc:
                self._json({"error": str(exc), "report": None}, 500)
        elif path == "/api/licence_preflight":
            self._json(licence_preflight(self._on_screen()))
        elif path == "/api/identities":
            # Scoped, like every other read on this page. Unscoped it opened
            # the box's default ledger, so a signed-in tenant was shown some
            # other account's identity map -- the same failure _account_env
            # documents for the action buttons, in the one place where the
            # rows ARE addresses belonging to someone else.
            self._json(identities_payload(self._on_screen()))
        elif path == "/api/config":
            from config import Settings as _S
            self._json({"config": read_config(self._on_screen()),
                        "env_path": ENV_PATH,
                        "uploads": uploads_status(),
                        "auth_modes": AUTH_MODES,
                        "auth_mode": _S().auth_mode,
                        "run_mode": _S().run_mode,
                        "run_modes": _RUN_MODES(),
                        "seed_scales": list(SEED_SCALES),
                        "deploy": read_deploy_config(),
                        "host": host_info()})
        elif path == "/oauth/callback":
            # Google redirects the admin's browser back here after consent.
            tenant = "source" if "source" in (self.headers.get("Referer") or "") else None
            tenant = tenant or _PENDING.get("tenant", "source")
            full = f"http://localhost:{self.server.server_address[1]}{self.path}"
            res = oauth_finish(tenant, full)
            msg = (f"<h2>{'Connected' if res.get('ok') else 'Could not connect'}</h2>"
                   f"<p>{html.escape(res.get('account') or res.get('error',''))}</p>"
                   f"<p>You can close this tab and return to the migration UI.</p>")
            self._send(200, f"<html><body style='font:15px sans-serif;padding:40px'>"
                            f"{msg}</body></html>".encode(), "text/html; charset=utf-8")
        elif path == "/api/queue":
            # Poll-driven dispatch, on top of the on_finish hook. The hook
            # only fires for jobs THIS process started; a migrate launched
            # by api_server.py frees its slot in a different process, and
            # without this the queue would sit full-looking until somebody
            # ran a webui job. Cheap: reap_dead + one indexed SELECT.
            try:
                job_queue.dispatch_one(_queue_starter, job_queue.RUNNER_WEBUI)
            except Exception as exc:  # noqa: BLE001
                print(f"queue dispatch on poll failed: {exc}", flush=True)
            # "Mine" is relative to the account being looked at, as /api/job's is: a superadmin
            # viewing account 3 saw that account's own verify labelled "another account".
            viewing, scope_err = resolve_target_account(
                self._account_id(), query.get("account", [""])[0] or None)
            if scope_err:
                self._json({"error": scope_err}, 403)
                return
            self._json(queue_payload(viewing))
        elif path == "/api/job":
            since = 0
            if "since=" in self.path:
                try:
                    since = int(self.path.split("since=")[1].split("&")[0])
                except ValueError:
                    since = 0
            # An operator can start a job on another account's tenant (the
            # wipe and reset buttons take an account id), so they have to be
            # able to watch it -- otherwise the UI launches work it cannot
            # then show, and the only way to see the output is the box.
            watching, scope_err = resolve_target_account(
                self._account_id(), query.get("account", [""])[0] or None)
            if scope_err:
                self._json({"error": scope_err}, 403)
                return
            # The name is honoured, not decorative: see _job_snapshot.
            self._json(_job_snapshot(watching, since,
                                     query.get("name", [""])[0] or None))
        elif path == "/api/dms_status":
            # The DMS import runs on its own Job (parallel to the migration),
            # so it has its own status feed rather than /api/job's. The account is the one the page is
            # VIEWING when it names one, like every other feed: the header's migration picker said
            # gorkhatweed while the page showed account 3, and the DMS went to account 2 (8 Nov 2026).
            since = 0
            if "since=" in self.path:
                try:
                    since = int(self.path.split("since=")[1].split("&")[0])
                except ValueError:
                    since = 0
            asked = self.path.split("account=")[1].split("&")[0] if "account=" in self.path else None
            watching, scope_err = resolve_target_account(self._account_id(), asked or None)
            if scope_err:
                self._json({"error": scope_err}, 403)
                return
            self._json(get_parallel_job(watching, "dms_import").snapshot(since))
        elif path == "/api/dms_metrics":
            # DMS counters live only in Google's console, so they are scraped
            # into a cache file (dms_migrate --status) and served from there;
            # a refresh is a separate browser job the UI can trigger.
            asked = self.path.split("account=")[1].split("&")[0] if "account=" in self.path else None
            watching, scope_err = resolve_target_account(self._account_id(), asked or None)
            if scope_err:
                self._json({"error": scope_err}, 403)
                return
            self._json(_dms_metrics_payload(watching))
        elif path == "/api/job_history":
            # The last COMPLETED run of a given job name, read back from
            # disk -- covers exactly the gap /api/job can't: a browser tab
            # opened (or refreshed) after the server itself already
            # restarted, where nothing is running and nothing is left in
            # memory to report. See Job._save_result().
            name = ""
            if "name=" in self.path:
                name = urllib.parse.unquote(self.path.split("name=")[1].split("&")[0])
            # One specific past run, by id. Without this, "history" could
            # only ever mean the newest run of each name -- opening the
            # third-oldest seed handed back the newest seed's transcript.
            run = query.get("run", [""])[0]
            if run:
                self._json({"result": load_job_archive(self._account_id(), run)})
            elif name:
                self._json({"result": load_job_result(self._account_id(), name)})
            else:
                # No name: every completed run this account has a record of.
                # Jobs used to show only what was running, so a seed that
                # finished -- or died -- left nothing on the page at all,
                # and the operator's only evidence was a transcript on the
                # box they could not reach from the UI.
                self._json({"jobs": completed_jobs(self._account_id())})
        elif path == "/api/deploy_history":
            self._json({"history": load_deploy_history()})
        elif path == "/api/deploy_status":
            self._json(deploy_status())
        elif path == "/console" or path == "/console/":
            self._serve_console()
        elif path.startswith("/app/assets/"):
            self._serve_spa_asset(path)
        elif path == "/app" or path == "/app/" or path.startswith("/app/"):
            # Client-side routes (e.g. /app/mission-control) all resolve to
            # the same index.html -- the SPA's own router takes it from
            # there, same as any other client-routed single-page app.
            self._serve_spa_index()
        else:
            self._json({"error": "not found"}, 404)

    def _do_POST(self) -> None:
        # No POST on this server is part of signing in -- login and signup
        # live on api_server (/api/v2/auth/*) -- so every one of them needs
        # a credential, /api/run above all.
        if not self._authorised():
            self._deny()
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > 2 * MAX_UPLOAD:
            self._json({"ok": False, "error": "request body too large"}, 413)
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._json({"ok": False, "error": "bad json"}, 400)
            return
        if not self._may("POST", self.path):
            return
        route = self._POST_ROUTES.get(self.path)
        if route is None:
            self._json({"ok": False, "error": "not found"}, 404)
            return
        route(self, body)

    def _post_oauth_begin(self, body: dict) -> None:
        tenant = body.get("tenant", "")
        if tenant not in ("source", "target"):
            self._json({"ok": False, "error": "tenant must be source or target"}, 400)
            return
        _PENDING["tenant"] = tenant
        self._json(oauth_begin(tenant, self.server.server_address[1]))
        return

    def _post_oauth_disconnect(self, body: dict) -> None:
        from config import Settings
        import oauth_store

        tenant = body.get("tenant", "")
        if tenant not in ("source", "target"):
            self._json({"ok": False, "error": "tenant must be source or target"}, 400)
            return
        oauth_store.TokenStore(Settings().oauth_token_dir).clear(tenant)
        # Deliberately worded: the local token is gone, but the grant still
        # exists at Google until an admin revokes it in their own console.
        self._json({"ok": True,
                    "msg": f"{tenant} token removed locally; access is still "
                           f"granted at Google until revoked in the admin console"})
        return

    def _post_queue_cancel(self, body: dict) -> None:
        # Scoped to the caller's own account unless they are the
        # operator: a shared queue where anyone can drop anyone's work
        # is worse than no queue.
        caller = self._account_id()
        scope = None if caller in (None, 1) else caller
        dropped = job_queue.cancel(int(body.get("id") or 0),
                                   account_id=scope)
        self._json({"ok": dropped,
                    "error": "" if dropped else
                             "not queued (already started, cancelled, "
                             "or belongs to another account)"})
        return

    def _post_seed(self, body: dict) -> None:
        # Same bug resolve_target_account's docstring names: a
        # superadmin picking another account's domain (SeedDomainPicker
        # lists every account's) got "set the source domain in step 2
        # first" back -- silently resolved to the OPERATOR's account.
        account_id, scope_err = resolve_target_account(
            self._account_id(), body.get("account_id"))
        if scope_err:
            self._json({"ok": False, "error": scope_err}, 403)
            return
        if not _subscription_ok(account_id):
            self._json({"ok": False, "error": "subscription inactive"}, 402)
            return
        not_ready = _not_ready(account_id, "source")
        if not_ready:
            self._json({"ok": False, "error": not_ready}, 409)
            return
        if not _seed_ok(account_id):
            self._json({"ok": False, "error": "seeding is not enabled on this account"}, 403)
            return
        argv, env, err = seed_argv(body, account_id)
        if err:
            self._json({"ok": False, "error": err}, 400)
            return
        state, msg = launch_or_queue(
            account_id, "seed", argv, env=env,
            cwd=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "data-generator"),
            requested_by=_account_email(account_id),
            retry={"path": "/api/seed", "body": body})
        self._json({"ok": state != "error", "queued": state == "queued",
                    "msg": msg, "error": msg if state == "error" else ""})
        return

    def _post_repair_console_setup(self, body: dict) -> None:
        # The two steps with no API and no gcloud command -- the DWD
        # grant and the Chat app -- redone for a tenant already set up.
        # full_setup does both once; neither was reachable afterwards,
        # so a tenant whose setup died before those phases, or one set
        # up before a scope was added, had no route back except
        # re-running the whole setup against a project that exists.
        #
        # It runs HERE, on the box. /api/dwd/automate hands back a
        # command to run elsewhere because "this server is headless",
        # which stopped being true when dwd_helper._ensure_display()
        # learned to start Xvfb -- full_setup's own Chat phase has
        # relied on that for a while. Confirmed on this VPS:
        # _ensure_display() returns :100 and Chromium is installed.
        account_id, scope_err = resolve_target_account(
            self._account_id(), body.get("account_id"))
        if scope_err:
            self._json({"ok": False, "error": scope_err}, 403)
            return
        side = (body.get("side") or "source").strip()
        if side not in ("source", "target"):
            self._json({"ok": False, "error": "side must be source or target"})
            return
        # The domain the caller typed the password for. The job signs in to THIS
        # account's configured tenant on that side; live, the wizard setting up a
        # new pair sent the new admin's password to the old source's console sign-in.
        asked = (body.get("domain") or "").strip().lower()
        if asked:
            st_ = __import__("config").Settings(account_id=account_id) if account_id \
                else __import__("config").Settings()
            have = (getattr(st_, f"{side}_domain", "") or "").strip().lower()
            if asked != have:
                self._json({"ok": False, "error": (
                    f"{asked} is not this account's {side} ({have or 'none set up yet'}); "
                    f"its delegation is set when it is set up, nothing to narrow here")})
                return
        env = _account_env(account_id, dict(os.environ))
        # Environment, never argv -- a command line is readable by every
        # process on the box through ps.
        env["DWD_PASSWORD"] = body.get("admin_password") or ""
        if not env["DWD_PASSWORD"]:
            self._json({"ok": False, "error":
                        "the admin password is needed: both steps sign "
                        "in to a Google console and neither can prompt"})
            return
        # No --account-id here, deliberately: _account_env above sets
        # MIGRATION_DB, and a child given both follows it into the
        # per-account ledger hunting for tenant_configs that live in the
        # control plane. The environment already names the tenant, which
        # is why the flag is redundant as well as harmful.
        argv = [PY, "repair_console_setup.py", "--side", side]
        if not body.get("grant", True):
            argv.append("--skip-grant")
        if not body.get("chat", True):
            argv.append("--skip-chat")
        # Narrow the delegation to what this tenant is now for.
        #
        # Setup grants the union so a tenant works either way
        # immediately; once an operator says "migrate", the source's
        # write scopes have to GO, because the read-only source is the
        # guarantee the whole tool rests on and a wide grant makes it
        # untrue with nothing on screen to say so.
        purpose = (body.get("purpose") or "").strip()
        if purpose:
            if purpose not in ("seed", "migrate"):
                self._json({"ok": False, "error":
                            "purpose must be 'seed' or 'migrate'"})
                return
            argv += ["--purpose", purpose]
        if purpose and side == "source":
            # Seed and migrate each have their own key now, each delegated
            # exactly its own set: "narrow for seed/migrate" on one shared key
            # (an overwrite undone by the next switch) is that, done once.
            st_ = __import__("config").Settings(account_id=account_id) if account_id \
                else __import__("config").Settings()
            env["DWD_EMAIL_SOURCE"] = st_.source_admin or ""
            env["DWD_PASSWORD_SOURCE"] = env["DWD_PASSWORD"]
            argv = [PY, "separate_credentials.py"]
        label = ("separate seed and migrate keys" if purpose and side == "source"
                 else f"narrow scopes for {purpose}" if purpose
                 else "repair console setup")
        ok, msg = get_job(account_id).start(label, argv, env=env)
        self._json({"ok": ok, "error": "" if ok else msg})
        return

    def _post_configure_chat_app(self, body: dict) -> None:
        # Chat needs an app configured in the Cloud console before a
        # single chat.spaces() call stops returning 404 "Google Chat app
        # not found", and there is no API and no gcloud command for it.
        # full_setup does this once per tenant -- but a tenant whose
        # setup died before that phase's result was written had no route
        # back to it except re-running the whole setup against a project
        # that already exists. Live, that left 46 finished users with 46
        # chat 404s and no chat data at all.
        account_id, scope_err = resolve_target_account(
            self._account_id(), body.get("account_id"))
        if scope_err:
            self._json({"ok": False, "error": scope_err}, 403)
            return
        side = (body.get("side") or "source").strip()
        if side not in ("source", "target"):
            self._json({"ok": False, "error": "side must be source or target"})
            return
        from config import Settings as _Settings

        st = (_Settings(account_id=account_id) if account_id
              else _Settings())
        key = st.source_sa_key if side == "source" else st.target_sa_key
        admin = st.source_admin if side == "source" else st.target_admin
        try:
            import ensure_apis

            project = ensure_apis.project_of(key)
        except Exception as exc:      # noqa: BLE001
            self._json({"ok": False, "error":
                        f"could not read the project from {key}: "
                        f"{str(exc)[:120]}"})
            return
        if not project or not admin:
            self._json({"ok": False, "error":
                        "this tenant has no project or no admin on file"})
            return
        env = _account_env(account_id, dict(os.environ))
        # Environment, never argv: a command line is readable by every
        # process on the box through ps.
        env["DWD_PASSWORD"] = body.get("admin_password") or ""
        if not env["DWD_PASSWORD"]:
            self._json({"ok": False, "error":
                        "the admin password is needed to sign in to the "
                        "Cloud console"})
            return
        argv = [PY, "gcloud_browser_auth.py", "--configure-chat",
                "--project", project, "--admin", admin]
        ok, msg = get_job(account_id).start("configure chat app", argv,
                                            env=env)
        self._json({"ok": ok, "error": "" if ok else msg})
        return

    def _post_remove_tenant_setup(self, body: dict) -> None:
        # The most destructive endpoint here: it ends a tenant setup
        # rather than pausing or resetting it -- the data, the Cloud
        # project, the delegation grant and the saved configuration.
        #
        # The domain must be typed back, and is compared against
        # Settings(), never against anything in the body. A generic
        # confirm word proves someone read a dialog; the domain proves
        # they know which of two configured tenants they are pointed at,
        # which is the mistake worth catching when both are one click
        # apart on the same page.
        account_id, scope_err = resolve_target_account(
            self._account_id(), body.get("account_id"))
        if scope_err:
            self._json({"ok": False, "error": scope_err}, 403)
            return
        side = (body.get("side") or "").strip()
        if side not in ("source", "target"):
            self._json({"ok": False, "error": "side must be source or target"})
            return
        not_ready = _not_ready(account_id, side)
        if not_ready and (body.get("mode") or "remove").strip() in ("wipe", "remove", "delete_users"):
            self._json({"ok": False, "error": not_ready}, 409)
            return
        # Imported here, not relied on from the enclosing scope. Another
        # branch of this same method does `from config import Settings`
        # inside its own `if`, which makes Settings a LOCAL of do_POST
        # for every path through it -- so reaching it from a branch that
        # did not run raises UnboundLocalError, not NameError, and the
        # server returns a bare 502 with no body at all. The dialog
        # showed "Unexpected end of JSON input", which names the
        # symptom and nothing else.
        #
        # webui.py's own module docstring warns about exactly this
        # shape at line 70. It is easier to hit than it reads.
        from config import Settings as _Settings

        st = (_Settings(account_id=account_id) if account_id
              else _Settings())
        configured = (st.source_domain if side == "source"
                      else st.target_domain) or ""
        typed = (body.get("confirm_domain") or "").strip()
        if not configured or typed.lower() != configured.lower():
            self._json({"ok": False, "error":
                        f"{typed!r} is not the configured {side} domain "
                        f"({configured!r})"})
            return
        env = _account_env(account_id, dict(os.environ))
        # Never logged and never stored: it reaches the child as
        # environment and nothing writes it anywhere.
        env["DWD_PASSWORD"] = body.get("admin_password") or ""
        argv = [PY, "remove_tenant_setup.py", "--side", side,
                "--confirm-domain", configured]
        if account_id is not None:
            # Which setup to remove is on this account's row. Without it the child found no project, no grant and
            # no configuration, removed nothing, and said ok. (MIGRATION_DB under data/accounts/ no longer hides
            # the control plane from it: control_plane_db._db_path.)
            argv += ["--account-id", str(account_id)]
        # "wipe" empties the tenant and leaves it usable; "remove" also
        # takes the project, the grant and the configuration. Two very
        # different intentions behind one confirmation dialog, so the
        # caller has to say which -- an unrecognised value is refused
        # rather than defaulting to the destructive one.
        mode = (body.get("mode") or "remove").strip()
        if mode not in ("wipe", "remove", "remove_setup", "delete_users"):
            self._json({"ok": False, "error":
                        f"mode must be 'wipe', 'remove', 'remove_setup' "
                        f"or 'delete_users', got {mode!r}"})
            return
        if mode == "delete_users":
            # A different script entirely: wipe and remove empty a
            # tenant's DATA and leave the accounts, this deletes the
            # accounts themselves. wipe_target.py already owns that --
            # same typed-domain gate, its own assert_sandbox, and it
            # invalidates the ledger afterwards, without which the next
            # run skips every user it believes is migrated and reports
            # success against an empty tenant.
            #
            # Still no --account-id, for the reason the comment above
            # gives: _account_env has already pointed MIGRATION_DB at
            # this account's ledger, and a child told to resolve an
            # account follows it there looking for tenant_configs, a
            # control-plane-only table.
            argv = [PY, "wipe_target.py", "--side", side,
                    "--confirm-domain", configured, "--apply"]
        elif mode == "wipe":
            argv.append("--keep-setup")
        elif mode == "remove_setup":
            # Undo the Setup Wizard and NOTHING else: revoke the DWD
            # grant, delete the Cloud project, forget the config and the
            # key -- but leave the tenant's data alone. The wizard never
            # created data, so removing "what the wizard did" must not
            # wipe a tenant. --keep-data skips step 1 (the data wipe) and
            # runs only the teardown + config-forget.
            argv.append("--keep-data")
        # The side is in the name because the Jobs page takes a running
        # job's domain from its name: "wipe tenant data" against target2
        # was shown as the SOURCE domain for its whole run.
        label = {"wipe": f"wipe {side} data",
                 "delete_users": f"delete all {side} users",
                 "remove_setup": f"remove {side} setup (keep data)",
                 "remove": f"remove {side} setup"}[mode]
        ok, msg = get_job(account_id).start(label, argv, env=env)
        self._json({"ok": ok, "error": "" if ok else msg})
        return

    def _post_reset_target(self, body: dict) -> None:
        # Same targeting as reset_drive_ledger: an operator cleaning up
        # somebody else's tenant is the normal case here, and resolving
        # from the session alone silently aims at their own empty one.
        account_id, scope_err = resolve_target_account(
            self._account_id(), body.get("account_id"))
        if scope_err:
            self._json({"ok": False, "error": scope_err}, 403)
            return
        if not _subscription_ok(account_id):
            self._json({"ok": False, "error": "subscription inactive"}, 402)
            return
        not_ready = _not_ready(account_id, "target")
        if not_ready:
            self._json({"ok": False, "error": not_ready}, 409)
            return
        argv, env, err = reset_target_argv(body, account_id)
        if err:
            self._json({"ok": False, "error": err}, 400)
            return

        # reset_target.py lives at the repo root, unlike the seeder.
        state, msg = launch_or_queue(
            account_id, "reset target", argv, env=env,
            requested_by=_account_email(account_id), reset_request_id=body.get("reset_request_id"))
        self._json({"ok": state != "error", "queued": state == "queued",
                    "msg": msg, "error": msg if state == "error" else ""})
        return

    def _post_wipe_source(self, body: dict) -> None:
        account_id, scope_err = resolve_target_account(
            self._account_id(), body.get("account_id"))
        if scope_err:
            self._json({"ok": False, "error": scope_err}, 403)
            return
        if not _subscription_ok(account_id):
            self._json({"ok": False, "error": "subscription inactive"}, 402)
            return
        not_ready = _not_ready(account_id, "source")
        if not_ready:
            self._json({"ok": False, "error": not_ready}, 409)
            return
        argv, env, err = wipe_source_argv(body, account_id)
        if err:
            self._json({"ok": False, "error": err}, 400)
            return

        state, msg = launch_or_queue(
            account_id, "wipe source", argv, env=env,
            requested_by=_account_email(account_id))
        self._json({"ok": state != "error", "queued": state == "queued",
                    "msg": msg, "error": msg if state == "error" else ""})
        return

    def _post_wipe_target(self, body: dict) -> None:
        # Same targeting as reset_drive_ledger: an operator cleaning up
        # somebody else's tenant is the normal case here, and resolving
        # from the session alone silently aims at their own empty one.
        account_id, scope_err = resolve_target_account(
            self._account_id(), body.get("account_id"))
        if scope_err:
            self._json({"ok": False, "error": scope_err}, 403)
            return
        if not _subscription_ok(account_id):
            self._json({"ok": False, "error": "subscription inactive"}, 402)
            return
        not_ready = _not_ready(account_id, "target")
        if not_ready:
            self._json({"ok": False, "error": not_ready}, 409)
            return
        argv, env, err = wipe_target_argv(body, account_id)
        if err:
            self._json({"ok": False, "error": err}, 400)
            return

        state, msg = launch_or_queue(
            account_id, "wipe target", argv, env=env,
            requested_by=_account_email(account_id))
        self._json({"ok": state != "error", "queued": state == "queued",
                    "msg": msg, "error": msg if state == "error" else ""})
        return

    def _post_licences_assign(self, body: dict) -> None:
        from config import Settings as _S
        import tenant_inventory

        side = body.get("side", "target")
        if side not in ("source", "target"):
            self._json({"ok": False, "error": "side must be source or target"}, 400)
            return
        aid = self._on_screen()
        ok, msg = tenant_inventory.assign_license(
            _S(account_id=aid) if aid else _S(), side,
            body.get("email", ""), body.get("sku_id", ""))
        self._json({"ok": ok, "error": "" if ok else msg, "msg": msg})
        return

    def _post_identities_save(self, body: dict) -> None:
        self._json(save_identity_pair(
            body.get("source_email", ""), body.get("target_email", "")))
        return

    def _post_reset_drive_ledger(self, body: dict) -> None:
        account_id, scope_err = resolve_target_account(
            self._account_id(), body.get("account_id"))
        if scope_err:
            self._json({"ok": False, "error": scope_err}, 403)
            return
        if not _subscription_ok(account_id):
            self._json({"ok": False, "error": "subscription inactive"}, 402)
            return
        argv, env, err = reset_drive_ledger_argv(body, account_id)
        if err:
            self._json({"ok": False, "error": err}, 400)
            return

        state, msg = launch_or_queue(
            account_id, "reset drive ledger", argv, env=env,
            requested_by=_account_email(account_id), reset_request_id=body.get("reset_request_id"))
        self._json({"ok": state != "error", "queued": state == "queued",
                    "msg": msg, "error": msg if state == "error" else ""})
        return

    def _post_check(self, body: dict) -> None:
        self._json(live_check(body.get("kind", "")))
        return

    def _post_check_dwd(self, body: dict) -> None:
        invalidate_status()
        _refresh_snapshot()
        with _snap_lock:
            entry = _snaps.get(None)
            data = (entry or {}).get("data") or {}
        self._json({"ok": True, "status": data})
        return

    def _post_scope_diagnosis(self, body: dict) -> None:
        tenant = (body.get("tenant") or "").strip().lower()
        if tenant not in ("source", "target"):
            self._json({"ok": False, "error": "tenant must be 'source' or 'target'"}, 400)
            return
        self._json({"ok": True, "diagnosis": scope_diagnosis(tenant)})
        return

    def _post_checkstep(self, body: dict) -> None:
        try:
            n = int(body.get("step", 0))
        except (TypeError, ValueError):
            self._json({"ok": False, "error": "step must be a number"}, 400)
            return
        self._json(check_step(n))
        return

    def _post_runmode(self, body: dict) -> None:
        self._json(set_run_mode(body.get("mode", "")))
        return

    def _post_toggles(self, body: dict) -> None:
        self._json(set_toggles(body))
        return

    def _post_dwd_automate(self, body: dict) -> None:
        tenant = body.get("tenant", "")
        if tenant not in ("source", "target"):
            self._json({"ok": False,
                        "error": "tenant must be source or target"}, 400)
            return
        from config import Settings
        import dwd_helper

        st = Settings()
        base = os.path.dirname(os.path.abspath(__file__))
        key = st.source_sa_key if tenant == "source" else st.target_sa_key
        client_id = ""
        try:
            with open(key, encoding="utf-8") as fh:
                client_id = json.load(fh).get("client_id", "")
        except Exception:  # noqa: BLE001 - absent key is an early state
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        scopes = ""
        try:
            data = dwd_helper._load_payload(tenant)
            scopes = data.get("scopes", "")
        except Exception:  # noqa: BLE001 - never break the panel
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        if not client_id:
            self._json({"ok": False,
                        "error": f"upload the {tenant} service-account "
                                 f"key first (no client ID yet)"}, 400)
            return
        cmd = (f"cd {base} && "
               f"{sys.executable} dwd_helper.py --client-id {client_id} "
               f"--scopes {scopes!r}")
        # This server is headless (VPS), so it cannot open the browser
        # itself: hand the operator the exact command to run on a machine
        # with a display. --headful is the default inside the helper.
        self._json({"ok": True, "command": cmd, "client_id": client_id,
                    "scopes": scopes, "tenant": tenant,
                    "note": "run this on a machine with a browser"})
        return

    def _post_authmode(self, body: dict) -> None:
        self._json(set_auth_mode(body.get("mode", "")))
        return

    def _post_upload(self, body: dict) -> None:
        res = upload_credential(body.get("kind", ""), body.get("content", ""))
        self._json(res, 200 if res.get("ok") else 400)
        return

    def _post_config(self, body: dict) -> None:
        clean, err = validate_config(body)
        if err:
            self._json({"ok": False, "error": err}, 400)
            return
        box = self._caller()[1]          # env.sh is the box's own tenant
        if box:
            write_config(clean)
        # A signed-in account's tenant pair lives in tenant_configs, not
        # env.sh -- that is what every action button and the header read.
        # Writing only env.sh meant an account could correct its domain
        # here, be told "saved", and see nothing change anywhere, because
        # every reader was looking at the other place. env.sh is still
        # written for the single-tenant box that has no account row.
        acct = self._on_screen()
        saved_to = ENV_PATH
        if acct is not None:
            try:
                import accounts_auth
                accounts_auth.update_tenant_config(
                    acct, "source", domain=clean.get("SOURCE_DOMAIN"),
                    admin_email=clean.get("SOURCE_ADMIN"))
                accounts_auth.update_tenant_config(
                    acct, "target", domain=clean.get("TARGET_DOMAIN"),
                    admin_email=clean.get("TARGET_ADMIN"))
                saved_to = "this account's tenant config" + (f" (and {ENV_PATH})" if box else "")
            except Exception as exc:      # noqa: BLE001
                self._json({"ok": False,
                            "error": "not saved to this account's tenant config"
                                     + (f" (saved to {ENV_PATH})" if box else "") + f": {exc}"}, 500)
                return
        elif not box:
            self._json({"ok": False, "error": "superadmin only: this server's own tenant"}, 403)
            return
        self._json({"ok": True, "msg": f"saved to {saved_to}",
                    "config": read_config(acct)})
        return

    def _post_groq(self, body: dict) -> None:
        # Save the Groq API key (case-preserved -- it is not a domain) or
        # clear it with an empty string.
        if "key" in body:
            err = save_groq_key(body.get("key", ""))
            if err:
                self._json({"ok": False, "error": err}, 400)
                return
            self._json({"ok": True,
                        "msg": "saved to " + ENV_PATH,
                        "configured": bool(groq_api_key())})
            return
        self._json({"ok": False, "error": "no key field"}, 400)
        return

    def _post_groq_log(self, body: dict) -> None:
        # Ask Groq to summarise the current log tail + headline metrics.
        key = groq_api_key()
        if not key:
            self._json({"ok": False,
                        "error": "no Groq API key — add one in the Logs panel"},
                       400)
            return
        prompt = (body.get("prompt") or "").strip()[:2000]
        if not prompt:
            prompt = ("Summarise this migration's current state for "
                      "benchmarking and error reporting.")
        tail = "\n".join(logs_payload()["lines"][-500:])
        summary = _groq_run_summary()
        # The log itself, headed by the run's metrics: the summary used to go in its
        # place, so the diagnosis was asked to quote log lines it was never shown.
        text, err = _groq_analyze_log(
            f"{summary}\n\n{tail}" if summary else tail, prompt, key)
        if err:
            self._json({"ok": False, "error": err}, 502)
            return
        self._json({"ok": True, "text": text})
        return

    def _post_setup(self, body: dict) -> None:
        # This account's tenants, not the box's. Worse than the header
        # bug it shares a cause with: this one builds a setup.sh command
        # line out of the domains, so an unscoped read does not merely
        # display the wrong tenant -- it runs against it.
        cfg = read_config(self._on_screen())
        missing = [k for k, v in cfg.items() if not v]
        if missing:
            self._json({"ok": False,
                        "error": "save the domains and admins first (missing: "
                                 + ", ".join(missing) + ")"}, 400)
            return
        argv = ["bash", "setup.sh",
                "--source-domain", cfg["source_domain"],
                "--target-domain", cfg["target_domain"],
                "--source-admin", cfg["source_admin"],
                "--target-admin", cfg["target_admin"]]
        if body.get("keyless"):
            argv.append("--keyless")
        ok, msg = JOB.start("setup", argv, env=gcloud_env())
        self._json({"ok": ok, "error": "" if ok else msg})
        return

    def _post_deploy_config(self, body: dict) -> None:
        # Save-only: lets the VPS connection be entered once, from either
        # UI, before a Deploy is ever run -- see read_deploy_config().
        clean, err = validate_deploy_config(body)
        if err:
            self._json({"ok": False, "error": err}, 400)
            return
        write_config_raw(clean)
        self._json({"ok": True, "msg": f"saved to {ENV_PATH}"})
        return

    def _post_deploy(self, body: dict) -> None:
        clean, err = validate_deploy_config(body)
        if err:
            self._json({"ok": False, "error": err}, 400)
            return
        host, user = clean["DEPLOY_HOST"], clean["DEPLOY_USER"]
        port, ui_port = clean["DEPLOY_PORT"], clean["DEPLOY_UI_PORT"]
        key = clean["DEPLOY_KEY"]
        # Copying credentials to another machine is outward-facing and not
        # undoable, so it takes the same typed confirmation as a migration.
        creds = bool(body.get("include_credentials"))
        if creds and body.get("confirm") != "DEPLOY":
            self._json({"ok": False,
                        "error": "sending credentials to a host needs the "
                                 "confirmation phrase DEPLOY"}, 400)
            return
        # Remembered for next time regardless of how this run turns out --
        # a failed deploy (bad password prompt, network blip) still means
        # the operator typed a real host worth keeping.
        write_config_raw(clean)
        argv = [PY, "deploy_remote.py", "--host", host, "--user", user,
                "--port", port, "--ui-port", ui_port]
        if key:
            argv += ["--key", key]
        if creds:
            argv.append("--include-credentials")
        rec_id = record_deploy_start(host, user, port, ui_port, creds,
                                     host_info().get("commit", ""))
        ok, msg = JOB.start("deploy", argv,
                            on_finish=lambda rc: record_deploy_finish(rec_id, rc))
        if not ok:
            # Never started -- e.g. another job already running -- so
            # there is no process to ever call on_finish. Recording it
            # as its own immediate failure keeps the history honest
            # instead of leaving a permanently "in progress" ghost.
            record_deploy_finish(rec_id, None)
        self._json({"ok": ok, "error": "" if ok else msg})
        return

    def _post_host_restart(self, body: dict) -> None:
        if not self._caller()[1]:
            self._json({"ok": False, "msg": "superadmin only"}, 403)
            return
        import host_ops
        ok, msg = host_ops.restart(str(body.get("unit") or ""), host_busy())
        log.warning("host restart %s by account %s: %s", body.get("unit"), self._account_id(), msg)
        self._json({"ok": ok, "msg": msg}, 200 if ok else 409)
        return

    def _post_stop(self, body: dict) -> None:
        # The account whose job this is. /api/run starts jobs under
        # get_job(account_id); stopping the global JOB instead meant a
        # tenant could start work it could not then stop -- pressed
        # live, Stop reported success and the run carried on.
        account_id, scope_err = resolve_target_account(
            self._account_id(), body.get("account_id"))
        if scope_err:
            self._json({"ok": False, "msg": scope_err}, 403)
            return
        force = bool(body.get("force"))
        job = get_job(account_id)

        # Recorded BEFORE the signal, like every other destructive
        # action here. Stop kills work: a SIGINT ended a thirteen-hour,
        # 200-user seed a few minutes short of writing its manifest, and
        # afterwards there was nothing anywhere saying who had asked for
        # that or why -- operator_actions_log had no row, the job log had
        # only a KeyboardInterrupt traceback. An operator reconstructing
        # it could not get past "something sent a signal".
        #
        # Best-effort: an audit table that is unwritable must not stop
        # someone halting a runaway job.
        # Never empty: begin_action refuses an empty reason, and a Stop pressed
        # without one went unrecorded -- every kill behind incidents #7, #8, #10
        # and #12 then read as a crash (run_watch.stopped_by looks for this row).
        stop_reason = (str(body.get("reason") or "").strip()[:300]
                       or ("Stop pressed again (forced), no reason given" if force
                           else "Stop pressed, no reason given"))
        _stop_action = None
        try:
            _stop_action = cpdb.begin_action(
                actor=_account_email(account_id), actor_role="operator",
                action="stop job (force)" if force else "stop job",
                reason=stop_reason,
                target=(job.name if job.running else "external process"),
                params={"force": force, "pid": getattr(job.proc, "pid", None)},
                account_id=account_id)
        except Exception as exc:  # noqa: BLE001
            print(f"could not record the stop: {exc}", flush=True)

        def _note(outcome: str, detail: str) -> None:
            if _stop_action is not None:
                cpdb.finish_action(_stop_action, outcome, detail[:300])

        if job.running:
            # A second Stop forces, from any page (job_admission.stop_asked).
            pid = getattr(job.proc, "pid", None)
            force = force or job_admission.stop_asked(pid)
            msg = job.stop(force)
            if pid:
                job_admission.note_stop(pid)
            _note("done", f"{msg} (pid {pid})")
            self._json({"ok": True, "msg": msg})
        else:
            jobs = _external_processes()
            # Only the job the caller is looking at -- its own pid, or the
            # one /api/job describes (jobs[0]) for an older client. This
            # signalled EVERY listed process: with tally.py listed, one
            # account's tally Stop would have stopped another account's
            # migration too. A pid the scan does not list is never touched.
            # Of this migration only; a superadmin may name any listed pid, or stop one nobody owns.
            sup = self._caller()[1]
            jobs = [j for j in jobs if j.get("account") == account_id
                    or (sup and (j.get("account") is None or body.get("pid") is not None))]
            jobs = _external_stop_targets(jobs, body.get("pid"))
            if not jobs:
                _note("done", "nothing running")
                self._json({"ok": True, "msg": "nothing running"})
            else:
                sent = []
                hard = False
                for j in jobs:
                    # A second Stop forces, from any page (job_admission).
                    this_hard = force or job_admission.stop_asked(j["pid"])
                    hard = hard or this_hard
                    try:
                        # Same cooperative SIGINT the webui's own Stop uses:
                        # the engine finishes in-flight items, then resumes.
                        os.kill(j["pid"], signal.SIGKILL if this_hard
                                else signal.SIGINT)
                        sent.append(str(j["pid"]))
                        if not this_hard:
                            job_admission.note_stop(j["pid"])
                    except (ProcessLookupError, PermissionError):
                        pass
                verb = "kill" if hard else "interrupt"
                msg = (f"{verb} sent to {len(sent)} external "
                       f"process(es): {', '.join(sent)}") if sent \
                    else "external process(es) already gone"
                _note("done", msg)
                self._json({"ok": True, "msg": msg})
        return

    def _post_run(self, body: dict) -> None:

        name = body.get("action", "")
        spec = ACTIONS.get(name)
        if not spec:
            # The whitelist is the security boundary: an unknown name is
            # simply not runnable, whatever it contains.
            self._json({"ok": False, "error": f"unknown action {name!r}"}, 400)
            return
        if spec.get("destructive") and body.get("confirm") != spec.get("confirm"):
            self._json({"ok": False,
                        "error": f"{spec['label']} needs confirmation"}, 400)
            return

        # Which tenant this action is about. Without it every button ran
        # against env.sh -- see _account_env.
        account_id, scope_err = resolve_target_account(
            self._account_id(), body.get("account_id"))
        if scope_err:
            self._json({"ok": False, "error": scope_err}, 403)
            return
        if not _subscription_ok(account_id):
            self._json({"ok": False, "error": "subscription inactive"}, 402)
            return

        # count-only verifies; phased_migrate performs. Only the verifier
        # widens itself from the ledger -- a migration must still do exactly
        # what its checkboxes say, or a toggle would mean nothing.
        # The DMS import only drives a browser to press Start; Google does the
        # copying server-side, so it neither needs env.sh's service accounts
        # nor the one-heavy-job slot -- it runs in parallel with the engine
        # migration, which is the point of handing mail to Google.
        if spec.get("browser"):
            env = _dms_env(account_id)
        elif name in _PHASE_GATED_ACTIONS:
            env = _account_env(account_id,
                               _service_env(account_id,
                                            from_ledger=(name == "phased_count_only")))
        else:
            env = _account_env(account_id, gcloud_env())

        # Only the launch actions honour the toggles; every other action has
        # a fixed argv and no business inheriting a per-run choice.
        if name in _LAUNCH_KEYS:
            env = _launch_env(env)

        # The one per-run setting an action takes: how many users discovery
        # scans at once (the perf plan's test 9). Discovery is read-bound and
        # used to borrow the migration's write-bound worker count.
        if name == "discover":
            env, err = _discover_env(body, env)
            if err:
                self._json({"ok": False, "error": err}, 400)
                return

        if name == "configuration_apply_groups":
            reviewed = str(body.get("review_hash") or "")
            if len(reviewed) != 64 or any(c not in "0123456789abcdef" for c in reviewed):
                self._json({"ok": False, "error": "Inspect and review the configuration plan first."}, 400)
                return
            env["CONFIGURATION_REVIEW_HASH"] = reviewed

        argv = _action_argv(name)
        if name == "ab_matrix":
            argv, err = _ab_matrix_argv(account_id, body, argv)
            if err:
                self._json({"ok": False, "error": err}, 400)
                return
        if name in ("dms_import", "dms_reconcile", "dms_wipe", "dms_wipe_dry"):
            if name != "dms_import" and not body.get("users"):
                self._json({"ok": False, "error": "name the users to record"}, 400)
                return
            argv, err = _dms_pilot_argv(account_id, body, argv)
            if err:
                self._json({"ok": False, "error": err}, 400)
                return

        if spec.get("parallel"):
            # A dedicated Job instance so it does not collide with the
            # account's primary migration Job (one process each). /api/job
            # keeps showing the migration; this job has its own status feed.
            # Recording deliveries shares the import's slot: one feed (/api/dms_status), never both at once.
            job = get_parallel_job(account_id, "dms_import" if name in ("dms_reconcile", "dms_wipe", "dms_wipe_dry") else name)
            ok, msg = job.start(spec["label"], argv, env=env)
            self._json({"ok": ok, "error": None if ok else msg})
            return

        state, msg = launch_or_queue(
            account_id, spec["label"], argv, env=env,
            requested_by=_account_email(account_id))
        self._json({"ok": state != "error", "queued": state == "queued",
                    "msg": msg, "error": None if state != "error" else msg})

    # Every POST route, one method each: a name one route binds is no longer a local of
    # every other (an import inside one branch of a single _do_POST once made Settings
    # unbound in another -- UnboundLocalError, live, on the wipe endpoint).
    _POST_ROUTES = {
        "/api/oauth/begin": _post_oauth_begin,
        "/api/oauth/disconnect": _post_oauth_disconnect,
        "/api/queue/cancel": _post_queue_cancel,
        "/api/seed": _post_seed,
        "/api/repair_console_setup": _post_repair_console_setup,
        "/api/configure_chat_app": _post_configure_chat_app,
        "/api/remove_tenant_setup": _post_remove_tenant_setup,
        "/api/reset_target": _post_reset_target,
        "/api/wipe_source": _post_wipe_source,
        "/api/wipe_target": _post_wipe_target,
        "/api/licences/assign": _post_licences_assign,
        "/api/identities/save": _post_identities_save,
        "/api/reset_drive_ledger": _post_reset_drive_ledger,
        "/api/check": _post_check,
        "/api/check_dwd": _post_check_dwd,
        "/api/scope_diagnosis": _post_scope_diagnosis,
        "/api/checkstep": _post_checkstep,
        "/api/runmode": _post_runmode,
        "/api/toggles": _post_toggles,
        "/api/dwd/automate": _post_dwd_automate,
        "/api/authmode": _post_authmode,
        "/api/upload": _post_upload,
        "/api/config": _post_config,
        "/api/groq": _post_groq,
        "/api/groq_log": _post_groq_log,
        "/api/setup": _post_setup,
        "/api/deploy_config": _post_deploy_config,
        "/api/deploy": _post_deploy,
        "/api/host/restart": _post_host_restart,
        "/api/stop": _post_stop,
        "/api/run": _post_run,
    }


def main(argv: list[str] | None = None) -> int:
    # Loud, once, at boot. A domain someone turned protection OFF for is
    # the state that should be impossible to forget -- a protected one is
    # the expected case and announcing it every start trains people to skim.
    import domain_guard

    _report = domain_guard.startup_report()
    if _report:
        print(_report, flush=True)
    ap = argparse.ArgumentParser(description="Local web UI for the migration.")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--host", default="127.0.0.1",
                    help="leave this alone unless you know exactly why")
    args = ap.parse_args(argv)

    # Before serving anything: a restart must not silently undo a choice.
    _load_run_state()

    # Load env.sh before serving anything.
    #
    # Settings reads os.environ at construction. Previously the environment
    # only got populated as a side effect of the first status poll (State()
    # does it), so any request arriving before that -- a credential test, a
    # seed -- saw defaults instead of the configured domains and admins, and
    # reported the admin address as unset while it sat in env.sh all along.
    # Configuration must not depend on which endpoint happened to be hit first.
    try:
        from wizard import load_env

        loaded = load_env(ENV_PATH)
        for key, value in loaded.items():
            os.environ.setdefault(key, value)
        if loaded:
            print(f"loaded {len(loaded)} setting(s) from {ENV_PATH}")
    except Exception as exc:  # noqa: BLE001 - the UI should still start
        print(f"could not read {ENV_PATH}: {exc}")

    _reconcile_active_jobs()

    if args.host not in ("127.0.0.1", "localhost"):
        print("\n*** WARNING ***")
        print(f"Binding to {args.host} exposes command execution on this host to")
        print("anyone who can reach that address. There is no authentication here")
        print("by design -- the loopback bind IS the authentication. Use an SSH")
        print("tunnel instead:\n")
        print(f"    ssh -L {args.port}:localhost:{args.port} root@this-host\n")

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Migration UI on http://{args.host}:{args.port}")
    print(f"\nFrom your laptop:\n    ssh -L {args.port}:localhost:{args.port} "
          f"root@<this-host>\nthen open http://localhost:{args.port}\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
