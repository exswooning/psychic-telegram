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
import contextlib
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
import fleet_agent  # stdlib-only; shares the process-scan naming rule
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


def _pct(done: int, total: int) -> float:
    """Percentage, keeping the part that whole numbers throw away.

    round() to an integer reports the first finished user of two hundred as
    0% -- work completed, progress none, for as long as it takes the second
    one to land. On a run whose users take seventy-five minutes each that is
    an hour and a quarter of a page saying nothing happened.

    Two decimals is the resolution at which one item of ten thousand still
    moves the number, and no more: a percentage with six decimals is not
    more honest, only harder to read.
    """
    if total <= 0:
        return 0.0
    return round(min(done, total) / total * 100, 2)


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


def _current_phase(lines: list[str]) -> list[str]:
    """Only the newest phase's output.

    _counter_progress_pct takes the highest [done/total] it can see. Across
    a two-phase transcript that is the FINISHED phase's own [200/200]: live,
    a chained reset-then-seed job showed 100% and "ETA 0s" while the seed
    underneath it had finished nobody at all, 16 minutes in. Progress means
    progress through the phase that is actually running.
    """
    start = 0
    for i, ln in enumerate(lines):
        if _PHASE_START_RE.match(ln) or "verify + repair dispatched for " in ln:
            start = i
    return lines[start:] if start else lines


def _counter_progress_pct(lines: list[str]) -> int | None:
    """Highest [done/total] seen, as a percentage. None if nothing counts.

    Highest rather than last: the lines arrive in completion order from a
    thread pool, so the newest line is not reliably the largest.
    """
    best = None
    for ln in lines:
        for m in _COUNTER_RE.finditer(ln):
            done, total = int(m.group(1)), int(m.group(2))
            if total <= 0:
                continue
            pct = _pct(done, total)
            best = pct if best is None else max(best, pct)
    return best


_CONTENT_STEPS_RE = re.compile(r"content: ([\d,]+) of ([\d,]+) steps")
_FILL_BYTES_RE = re.compile(r"([\d,.]+) GB uploaded of ([\d,.]+) GB planned"
                            r"(?:, ([\d,]+) of ([\d,]+) user\(s\) planned)?")


def _seed_job_pct(lines: list[str]) -> float | None:
    """How far through ITS OWN work this seed is, from its newest heartbeat --
    not users finished, which a one-user seed reads as 0% for all 38 minutes of a
    30 GB run. Content steps (one per service per user, a total known before the
    run starts) while any remain; then the fill in bytes, but only once every
    user's fill is planned -- before that the planned total is still growing,
    and a share of a growing total is not progress. None when neither applies."""
    num = lambda x: float(x.replace(",", ""))      # noqa: E731
    for ln in reversed(lines):
        c, f = _CONTENT_STEPS_RE.search(ln), _FILL_BYTES_RE.search(ln)
        if not (c or f):
            continue
        if c and num(c.group(1)) < num(c.group(2)):
            return _pct(int(num(c.group(1))), int(num(c.group(2))))
        if f and f.group(3) and num(f.group(3)) >= num(f.group(4)) and num(f.group(2)) > 0:
            return min(100.0, round(100 * num(f.group(1)) / num(f.group(2)), 2))
        return None
    return None


def _seed_progress_pct(lines: list[str]) -> int | None:
    """How far through the user list this seed has got, as a percentage.

    ATTEMPTED, not succeeded -- a failed user is still a user the run will
    not come back to, so it is progress through the list and it is what an
    ETA has to be built from. It is emphatically not a success rate: live, a
    run sat at 38% having finished nothing at all, every one of its 76
    attempts a failure. The callers that show this number show the finished
    and failed counts beside it for exactly that reason.
    """
    total = None
    for ln in lines:
        m = _SEED_TOTAL_RE.match(ln)
        if m:
            total = int(m.group(1))
            break
    if not total:
        return None
    # Occurrences, not lines: an interleaved line can carry two records, and
    # counting it once loses the other.
    attempted = sum(len(_SEED_DONE_RE.findall(ln)) + len(_SEED_FAILED_RE.findall(ln))
                    for ln in lines)
    return _pct(attempted, total)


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
                    env=env,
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


def job_result_path(account_id: int | None, name: str) -> str:
    """One file per (account, job name) -- only the *last* completed run is
    kept, not a history. operator_actions_log already covers audit/history
    for gated actions; this is just "what did the thing I just ran actually
    do", which a restart must not be able to erase.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    d = os.path.join(here, "logs", "jobs", "_none" if account_id is None else str(account_id))
    safe_name = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "job"
    return os.path.join(d, f"{safe_name}.json")


def job_log_path(account_id: int | None, name: str) -> str:
    """The live transcript of the CURRENT run, beside its saved result.

    Separate from job_result_path's .json (which is only written once the
    run finishes): this is the file the child process writes to directly
    while it runs, so it is readable by anything, at any time, including a
    freshly restarted server that never held this job in memory.
    """
    return job_result_path(account_id, name)[: -len(".json")] + ".log"


def start_run_log(account_id: int | None, name: str) -> str:
    """A file of its own for the run about to start; `job_log_path` then points at it.

    Until now every run appended to (or truncated) the one `<job>.log`, so a long job's log mixed
    several runs and a truncating launcher erased the last one. The run's file is
    `runs/<job>.<UTC time>.log` beside it, and `<job>.log` becomes a symlink to it: every reader
    that opens, stats or lists `<job>.log` is unchanged. A plain `<job>.log` from before per-run
    files is kept as `runs/<job>.<its mtime>.log`, not lost.
    """
    path = job_log_path(account_id, name)
    folder = os.path.dirname(path)
    runs = os.path.join(folder, "runs")
    os.makedirs(runs, exist_ok=True)
    stem = os.path.basename(path)[: -len(".log")]
    if os.path.isfile(path) and not os.path.islink(path):
        os.replace(path, os.path.join(runs, f"{stem}.{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(os.path.getmtime(path)))}.old.log"))
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    run, n = os.path.join(runs, f"{stem}.{stamp}.log"), 1
    while os.path.exists(run):          # two runs in one second
        n += 1
        run = os.path.join(runs, f"{stem}.{stamp}-{n}.log")
    tmp = f"{path}.{os.getpid()}.tmp"
    with contextlib.suppress(OSError):
        os.unlink(tmp)
    os.symlink(os.path.relpath(run, folder), tmp)
    os.replace(tmp, path)               # atomic: a reader sees the old run's file or the new one
    return run


# <stem>.<epoch seconds>.json -- one finished run. The stem itself never
# contains a dot (job_result_path collapses everything but [a-z0-9] to "_"),
# so this cannot mistake a job name for a timestamp.
ARCHIVE_RE = re.compile(r"^(?P<stem>[^.]+)\.(?P<ts>\d{9,})\.json$")

# Roughly a year of daily runs, bounded so a box that seeds every hour does
# not fill a disk with 2000-line transcripts nobody will read.
ARCHIVE_KEEP = 200


def prune_job_archives(d: str, keep: int | None = None) -> None:
    """Drop the oldest archived runs past `keep`. Best-effort by design:
    losing history is not worth failing a job save over.

    The default is read here rather than bound to the signature, so
    changing ARCHIVE_KEEP actually changes what this keeps."""
    keep = ARCHIVE_KEEP if keep is None else keep
    try:
        arch = [f for f in os.listdir(d) if ARCHIVE_RE.match(f)]
    except OSError:
        return
    if len(arch) <= keep:
        return
    # By the timestamp in the name, not mtime -- a redeploy's rsync rewrites
    # mtimes and would otherwise make the whole history look equally new.
    arch.sort(key=lambda f: int(ARCHIVE_RE.match(f).group("ts")), reverse=True)
    for f in arch[keep:]:
        try:
            os.unlink(os.path.join(d, f))
        except OSError:
            pass


def completed_jobs(account_id: int | None) -> list[dict]:
    """Every completed run this account has a record of, newest first.

    Read off disk rather than from memory: a Job lives in this process only,
    so a restart -- i.e. every deploy -- loses the lot, and there have been
    several tonight. The transcripts survive precisely so the page does not
    have to.

    Summaries only. The lines are the large part and are fetched per job by
    the existing ?name= route when someone opens one.
    """
    out: list[dict] = []
    try:
        d = os.path.dirname(job_result_path(account_id, "x"))
        files = os.listdir(d)
    except OSError:
        return out

    def row(res: dict, stem: str, run_id: str | None) -> dict:
        return {
            # runId addresses ONE run; name addresses "the latest run called
            # this". Both are here because the archives only start at the
            # first save after this shipped -- everything older can still
            # only be fetched by name.
            "runId": run_id,
            "name": res.get("name") or stem.replace("_", " "),
            "rc": res.get("rc"),
            "started": res.get("started"),
            "finished": res.get("finished"),
            "elapsed": res.get("elapsed"),
            "lineCount": res.get("line_count") or len(res.get("lines") or []),
            "fromTranscript": bool(res.get("from_transcript")),
            # Whether the request behind this run was recorded. Runs from
            # before that shipped have none, and cannot be replayed.
            "retryable": bool(res.get("retry")),
        }

    archived: set[str] = set()
    for f in files:
        m = ARCHIVE_RE.match(f)
        if not m:
            continue
        try:
            with open(os.path.join(d, f), encoding="utf-8") as fh:
                res = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        archived.add(m.group("stem"))
        out.append(row(res, m.group("stem"), f[: -len(".json")]))

    # Runs that finished before archives existed, and transcripts whose save
    # never happened at all -- one row each, because one run is all they can
    # prove. Skipped where the same job has archives: its newest archive IS
    # this file, and listing both showed every job twice.
    #
    # Both extensions, not just .json. A .json is written by the in-memory
    # Job when a run finishes; a .log is written by the child itself, the
    # whole time. So any run the Job object never owned -- a process started
    # outside it, or one that outlived the restart that forgot it -- has a
    # complete transcript and no result file, and listing only .json made it
    # invisible. Live: a five-hour 200-user seed left 611 KB of seed.log and
    # no seed.json, and the page showed one unrelated wipe as the entire
    # history of the account.
    seen: set[str] = set()
    for f in files:
        if ARCHIVE_RE.match(f):
            continue
        if f.endswith(".json"):
            stem = f[: -len(".json")]
        elif f.endswith(".log"):
            stem = f[: -len(".log")]
        else:
            continue
        if stem in archived or stem in seen:
            continue
        seen.add(stem)
        res = (load_job_result(account_id, stem.replace("_", " "))
               or load_job_result(account_id, stem))
        if res:
            out.append(row(res, stem, None))
    out.sort(key=lambda j: j.get("finished") or 0, reverse=True)
    return out


def load_job_archive(account_id: int | None, run_id: str) -> dict | None:
    """One archived run by id. The id comes from completed_jobs and is
    checked against ARCHIVE_RE before it touches a path -- it arrives from a
    query string, and `../../etc/passwd` is a job name as far as this
    function knows."""
    if not ARCHIVE_RE.match(f"{run_id}.json"):
        return None
    d = os.path.dirname(job_result_path(account_id, "x"))
    try:
        with open(os.path.join(d, f"{run_id}.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def load_job_result(account_id: int | None, name: str) -> dict | None:
    path = job_result_path(account_id, name)
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        pass
    # The .json is written by the in-memory Job when the run finishes. The
    # .log is written by the child itself, line by line, the whole time --
    # which is why it survives things the .json does not: a restart, a Job
    # object reused by the next run, a save that never happened.
    #
    # Live, a reset that removed 240 drive roots and 298,185 mail items left
    # a complete transcript and an empty .json, so "has this job ever run"
    # answered no about a run whose own output was sitting on disk. Reading
    # the transcript is the difference between "no record" and "no record in
    # the place I looked first".
    log = job_log_path(account_id, name)
    # Only the tail is read. A migrate transcript on the live box is 77MB,
    # and every byte before the last few hundred lines is thrown away here
    # anyway -- reading the whole file to discard it stalls the request and
    # holds the lot in memory. The first line of the window is dropped
    # because seeking lands mid-line.
    tail = 256 * 1024
    try:
        size = os.path.getsize(log)
        with open(log, encoding="utf-8", errors="replace") as fh:
            if size > tail:
                fh.seek(size - tail)
                fh.readline()
            lines = [ln.rstrip("\n") for ln in fh]
    except OSError:
        return None
    if not lines:
        return None
    return {"name": name, "rc": None, "running": False,
            # The transcript records no finish time -- nothing wrote one.
            # The file's own mtime is the last moment the run printed
            # anything, which is the closest true answer available and puts
            # the row in the right place in a list sorted by when things
            # ended. Rows with no time at all all sorted to the bottom
            # together, oldest-looking first.
            "finished": os.path.getmtime(log),
            "lines": lines[-400:], "from_transcript": True,
            # "at least this many" once the file was truncated -- the count
            # must not claim to have seen a 77MB file it only read the end of.
            "line_count": len(lines), "truncated": size > tail}


JOBS: dict[int | None, Job] = {}


def get_job(account_id: int | None) -> Job:
    """One Job instance per account, lazily created -- see the class
    docstring above for what a Job actually is. Only /api/seed,
    /api/reset_target, and the /api/job poller are account-scoped today;
    every other endpoint that launches or reads a Job (Setup Wizard,
    Deploy, stages/report payloads) still reads the plain `JOB` name below,
    which is simply JOBS[None] -- the legacy, single-tenant behaviour this
    had before per-account isolation existed, unchanged for account #1 and
    every caller with no account context to give."""
    if account_id not in JOBS:
        JOBS[account_id] = Job(account_id)
    return JOBS[account_id]


JOB = get_job(None)

_PARALLEL_JOBS: dict = {}


DMS_METRICS_FILE = os.getenv("DMS_METRICS_FILE",
                             os.path.join(HERE, "dms_metrics.json"))


def queue_payload(account_id: int | None = None) -> dict:
    """What is running, what is waiting, and what the queue has done.

    Deliberately includes other accounts' rows as names-and-positions only:
    "you are third" is useless without being able to see that the two ahead
    of you are real, and the old 503 told a tenant nothing at all about why
    their launch was refused.
    """
    job_admission.reap_dead()
    active = [j for j in job_admission.list_active() if job_admission.is_live(j)]
    return {
        "capacity": job_admission.MAX_CONCURRENT_TENANT_JOBS,
        "running": [{"jobName": j.get("job_name"), "startedAt": j.get("started_at"),
                     "mine": j.get("account_id") == account_id}
                    for j in active],
        "waiting": [{"id": w["id"], "jobName": w["job_name"],
                     "requestedBy": w.get("requested_by") or "",
                     "queuedAt": w.get("queued_at"), "position": i + 1,
                     "mine": w.get("account_id") == account_id}
                    for i, w in enumerate(job_queue.waiting())],
        "recent": [{"id": r["id"], "jobName": r["job_name"], "status": r["status"],
                    "requestedBy": r.get("requested_by") or "",
                    "queuedAt": r.get("queued_at"),
                    "finishedAt": r.get("finished_at"),
                    "detail": r.get("detail") or "",
                    "mine": r.get("account_id") == account_id}
                   for r in job_queue.recent(15)],
    }


def _dms_metrics_payload(account_id: int | None = None) -> dict:
    """The last DMS counters scraped from the console for THIS account (dms_migrate.metrics_path), plus their
    age. A fixed file named by DMS_METRICS_FILE (tests, one-off use) still wins."""
    import dms_migrate
    path = os.getenv("DMS_METRICS_FILE") or (dms_migrate.metrics_path(account_id) if account_id is not None
                                             else DMS_METRICS_FILE)
    data, age = None, None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        read_at = data.get("read_at")
        if read_at:
            age = int(time.time()) - int(read_at)
    except (FileNotFoundError, ValueError):
        pass
    return {"data": data, "ageSeconds": age,
            "eta": dms_migrate.import_eta(
                os.path.splitext(path)[0] + ".history.jsonl",
                dms_migrate.source_mail_total(account_context.db_path(account_id)) if account_id is not None else 0)}


def get_parallel_job(account_id: int | None, name: str) -> Job:
    """A Job instance for an action that runs alongside the account's main
    migration (e.g. the DMS mail import). Keyed separately so it neither
    blocks nor is blocked by the primary Job, and so its output is its own."""
    key = (account_id, name)
    if key not in _PARALLEL_JOBS:
        _PARALLEL_JOBS[key] = Job(account_id)
    return _PARALLEL_JOBS[key]


# --------------------------------------------------------------------------
# Launching heavy work: start it now, or stand it in line.
#
# Six endpoints had the same fifteen lines -- try_admit, 503 on refusal,
# start, release-if-start-refused -- and that 503 was the whole problem the
# queue exists to fix: a second account pressing Seed got "capacity is full,
# try again shortly" and a page showing nothing running, because the job
# filling the box belongs to someone else. Now the refusal enqueues.
# --------------------------------------------------------------------------

def _account_email(account_id: int | None) -> str:
    """Who asked. "operator" for the un-cookied legacy path, which is the
    honest label for it -- a queue whose every row says "" cannot tell one
    waiting tenant from another."""
    if account_id is None:
        return "operator"
    try:
        return (accounts_auth.get_account(account_id) or {}).get("email", "")
    except Exception:  # noqa: BLE001 - a name is never worth failing a launch
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return ""


def _env_overlay(env: dict | None) -> dict:
    """Only what this env changes about our own.

    The env builders (_account_env, gcloud_env, ...) return a full
    os.environ copy with a handful of keys overridden. Storing that whole
    copy in the control-plane DB would put the server's entire environment
    in a table AND pin the queued job to the environment of the process
    that queued it -- one deploy later, that is the stale one. The overlay
    is re-applied to whatever os.environ says at dispatch time.

    A key the builder *removed* is not represented; none of them remove.
    """
    if not env:
        return {}
    return {k: v for k, v in env.items() if os.environ.get(k) != v}


def _job_finished(account_id: int | None, label: str) -> None:
    """Free the slot, then give it to whoever is waiting.

    This is the only moment a slot reliably frees on this box, so it is the
    only place a dispatch is guaranteed to be tried. /api/queue also polls
    it, for the slots freed by the other process (api_server.py's migrate).
    """
    job_admission.release(account_id, label)
    try:
        job_queue.dispatch_one(_queue_starter, job_queue.RUNNER_WEBUI)
    except Exception as exc:  # noqa: BLE001 - a bad queue must not wedge Job
        print(f"queue dispatch after {label!r} failed: {exc}", flush=True)


def _queue_starter(account_id: int | None, label: str,
                   payload: dict) -> tuple[bool, str]:
    """Start a job dispatch_one has already taken the slot for.

    No release on failure: dispatch_one owns the slot it took and frees it
    itself, and releasing here as well would free the NEXT job's slot.
    """
    env = dict(os.environ, **payload.get("env", {})) or None
    if any(("dms_migrate.py" in a or "ab_transfer.py" in a) for a in payload["argv"]):
        # Its console logins are not stored in the queue (job_queue.without_secrets): read them again now.
        env = dict(env or os.environ, **{k: v for k, v in _dms_env(account_id).items()
                                         if job_queue.is_secret(k) and os.environ.get(k) != v})
    return get_job(account_id).start(
        label, list(payload["argv"]), env=env, cwd=payload.get("cwd") or None,
        on_finish=lambda rc: _job_finished(account_id, label),
        retry=payload.get("retry"), reset_request_id=payload.get("reset_request_id"))


def launch_or_queue(account_id: int | None, label: str, argv: list[str],
                    env: dict | None = None, cwd: str | None = None,
                    requested_by: str = "",
                    retry: dict | None = None,
                    reset_request_id: str | None = None) -> tuple[str, str]:
    """Run it now if the box has room, otherwise stand it in line.

    Returns (state, message) where state is "started", "queued" or "error".
    Queued is a success: the caller's work was accepted, it just has not
    begun. Reporting it as an error is what the old 503 did.
    """
    if reset_request_id is not None and (
            not isinstance(reset_request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", reset_request_id)):
        return "error", "invalid reset request ID"
    admitted, why = job_admission.try_admit(account_id, label)
    if admitted:
        ok, msg = get_job(account_id).start(
            label, argv, env=env, cwd=cwd,
            on_finish=lambda rc: _job_finished(account_id, label),
            retry=retry, reset_request_id=reset_request_id)
        if not ok:
            # Job.start() refused (e.g. this account's job is already
            # running) before ever spawning -- _drain(), and so on_finish,
            # never runs, and nothing else would free the slot just taken.
            job_admission.release(account_id, label)
            return "error", msg
        return "started", msg
    try:
        row = job_queue.enqueue(
            account_id, label,
            {"argv": list(argv), "env": _env_overlay(env), "cwd": cwd or "",
             "retry": retry, "reset_request_id": reset_request_id},
            requested_by=requested_by, reason=why,
            runner=job_queue.RUNNER_WEBUI)
    except job_queue.QueueFull as exc:
        return "error", str(exc)
    return "queued", (f"the box is busy -- queued at position "
                      f"{row['position']}; it will start on its own")


def _not_ready(account_id, side: str) -> str | None:
    """Why a destructive action on this account's side must wait: an open watch_tenant_ready incident."""
    import oversight
    return oversight.tenant_not_ready(account_id, side)


def _subscription_ok(account_id: int | None) -> bool:
    """The manual v1 billing gate -- webui.py's side of
    api_server.py's require_active_subscription(). No _gated()-equivalent
    exists here to hook once (this is stdlib http.server, not FastAPI), so
    each of the two account-scoped POST handlers checks inline.

    account_id in (None, 1) exempt for the same reason as the FastAPI
    side: that's the operator's own SSH-tunnel/legacy path, not a client."""
    if account_id in (None, 1):
        return True
    account = accounts_auth.get_account(account_id)
    return bool(account) and bool(account["subscription_active"])


def _seed_ok(account_id: int | None) -> bool:
    """Whether this account may write fabricated data into a tenant.
    Opt-in per account (see control_plane_db.py's column default) --
    unlike subscription, which is opt-out. Same operator exemption as
    _subscription_ok: this tooling exists because the operator needed it
    for rehearsal in the first place."""
    if account_id in (None, 1):
        return True
    account = accounts_auth.get_account(account_id)
    return bool(account) and bool(account["seed_enabled"])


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


def _process_output_tail(pid: int, name: str = "",
                         account_id: int | None = None) -> list[str]:
    """The last _EXT_TAIL_LEN lines of a process's own output, or [] when
    this process genuinely cannot see it.

    Resolution order, most-specific first:
      1. /proc/<pid>/fd/1, when stdout is redirected to a real file -- the
         normal shape for a migrate run over SSH, and (since Job.start()
         stopped using a pipe) for anything this server launched too.
      2. This job name's own on-disk transcript, which covers a job whose
         fd/1 is a now-dead pipe from a PREVIOUS server process.
      3. Nothing.

    Step 3 used to be "fall back to migration.log" -- confirmed live to be
    actively misleading rather than merely unhelpful: a running seed's
    stdout was an orphaned pipe, so the UI served a THREE-DAY-OLD log from
    an unrelated migrate run as that seed's live output, with no indication
    anything was wrong. An honest empty result lets the caller say "no
    output available" instead of showing a different job's history as if it
    were this one's.
    """
    path = None
    try:
        tgt = os.readlink(f"/proc/{pid}/fd/1")
        if os.path.isabs(tgt) and os.path.exists(tgt):
            path = tgt
    except OSError:
        pass
    if path is None and name:
        candidate = job_log_path(account_id, name)
        if os.path.exists(candidate):
            path = candidate
    if path is None:
        return []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = [ln.rstrip("\n") for ln in fh.readlines()[-_EXT_TAIL_LEN:]]
    except OSError:
        return []
    # Same filter Job._ingest_new_lines applies to a job this process owns.
    # Without it the two paths disagree about what a transcript contains,
    # and a detached run's feed opens with a five-line google FutureWarning
    # before any of its actual output.
    return [ln for ln in lines
            if "FutureWarning" not in ln and "warnings.warn" not in ln]


def _external_processes() -> list[dict]:
    """Running migration processes this webui did not start, as
    {pid, elapsed, name}. A migrate always sorts first so a seed running in
    another tab never hides the real migration."""
    try:
        out = subprocess.run(["ps", "-eo", "pid=,etimes=,args="],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:  # noqa: BLE001 - ps missing means nothing external running
        return []
    found: list[dict] = []
    own = str(os.getpid())
    shells = {"bash", "sh", "zsh", "dash", "fish", "-bash", "-sh", "-zsh", "-dash"}
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        pid, etimes, args = parts
        if pid == own:
            continue
        # A `bash -c "… main.py migrate …"` wrapper would otherwise look
        # exactly like a second migration. Only the real program token counts.
        if args.split(None, 1)[0] in shells:
            continue
        try:
            elapsed = int(etimes)
        except ValueError:
            continue
        # (?:^|[\s/]), not (?:^|/) -- Job.start() invokes every one of these
        # as [PY, "seed_sandbox.py", ...] (interpreter and script as
        # separate argv elements), so the real `ps` line always reads
        # "...python seed_sandbox.py ...": the script name is preceded by a
        # SPACE, never a "/". The slash-only version only ever matched a
        # direct path invocation ("/root/migration/seed_sandbox.py"), which
        # is not what this process actually launches -- confirmed live,
        # this silently never matched a single real seed/reset-target run,
        # so _external_processes() always reported none of them as
        # running. Same fix the main.py branch just below already has.
        name = next((label for script, label in _EXT_SCRIPTS.items()
                     if re.search(r"(?:^|[\s/])" + re.escape(script) + r"(?:\s|$)",
                                  args)), None)
        if name is None:
            # Not "the token after main.py": that is a FLAG whenever one
            # is passed -- api_server launches as
            #   main.py --account-id 7 migrate --services drive,gmail
            name = fleet_agent.main_command(args)
        if name is None:
            continue
        # A run for chosen users (--user ...) is measured against those users, not
        # the tenant: live, 2 users of 300 read 0% for the whole of their run.
        found.append({"pid": int(pid), "elapsed": elapsed, "name": name,
                      "users": re.findall(r"--user[=\s]+(\S+)", args)})
    found.sort(key=lambda x: (x["name"] != "migrate", -x["elapsed"], x["pid"]))
    return found


# job_admission.py job names this process itself admits (see get_job()'s own
# /api/seed, /api/reset_target, /api/reset_drive_ledger call sites) -- the
# only ones _reconcile_active_jobs() below has any business releasing.
def _discover_env(body: dict, env: dict) -> tuple[dict, str | None]:
    """The discover action's one per-run setting, DISCOVERY_WORKERS, or why not."""
    raw = body.get("workers")
    if raw in (None, ""):
        return env, None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = 0
    if not 1 <= n <= 64:
        return env, "workers must be 1-64"
    return {**env, "DISCOVERY_WORKERS": str(n)}, None


def _external_stop_targets(jobs: list[dict], want) -> list[dict]:
    """Which listed external process(es) a Stop is for: the caller's own pid,
    or -- for an older client that sends none -- the one /api/job describes
    (jobs[0]). Never every listed process: with tally.py listed, one account's
    tally Stop would have stopped another account's migration too."""
    if want is not None:
        return [j for j in jobs if str(j["pid"]) == str(want)]
    return jobs[:1]


_OWNED_JOB_NAMES = {"seed", "reset target", "reset drive ledger"}


def _reconcile_active_jobs() -> None:
    """Startup only: this process's own JOBS dict always starts empty, so
    any job_admission.py row for a job type THIS process owns is orphaned
    UNLESS the underlying child (protected from the restart itself by
    KillMode=process) is still actually alive.

    Confirmed live: a restart mid-seed left job_admission showing a seed
    admitted forever -- the real seed_sandbox.py process had long since
    exited, nothing in the new process ever calls release() for a job it
    never started, and job_admission.MAX_CONCURRENT_TENANT_JOBS=1 meant
    that phantom row permanently wedged the whole box at zero capacity --
    every subsequent seed/migrate/full-setup attempt, from any account,
    refused with "capacity is full" for a job that was not running at all.

    Startup-only, not polled: this state can only go stale exactly AT a
    restart, never in between -- reconciling on every request would just
    be a `ps` scan nothing between restarts could ever change the answer to.
    """
    try:
        active = job_admission.list_active()
    except Exception:  # noqa: BLE001 - best-effort, must not block startup
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return
    running = {p["name"]: p for p in _external_processes()}
    for row in active:
        name = row.get("job_name")
        if name not in _OWNED_JOB_NAMES:
            continue
        proc = running.get(name)
        if proc is None:
            job_admission.release(row.get("account_id"), name)
            print(f"released orphaned job_admission row: account={row.get('account_id')} "
                  f"job={name!r} (no matching process found at startup)", flush=True)
            continue
        # Still running: re-attach the row to it. The row this process
        # inherited was written before record_pid existed here, so its pid
        # is NULL -- and is_live() reads a pid-less row as dead once it is
        # 120s old, which reaped the admission of a job that was plainly
        # still going. That emptied Running Now, lifted the one-job cap,
        # and hid the job from job_supervisor, all while it worked.
        try:
            job_admission.record_pid(row.get("account_id"), name, proc["pid"])
            print(f"re-adopted running job: account={row.get('account_id')} "
                  f"job={name!r} pid={proc['pid']}", flush=True)
        except Exception as exc:  # noqa: BLE001 - never block startup
            print(f"could not re-adopt {name!r}: {exc}", flush=True)


def _external_job_snapshot(since: int = 0) -> dict | None:
    """A Job.snapshot()-shaped view of the primary external process, or None
    when nothing is running outside the webui. progressPct/eta reuse the same
    ledger-backed math a webui-launched migrate gets.

    `since` is honoured exactly as Job.snapshot() honours it: the caller's
    own cursor into the transcript. This used to keep a single module-level
    "what did I last send" per pid and return the diff against it, which
    made the response depend on who polled last rather than on who is
    asking -- so a browser opening the page fresh (since=0) received zero
    lines, because an earlier poll in the same server process had already
    "consumed" them. Confirmed live: a real seed's 21-line transcript was
    on disk and resolvable, and a new client still rendered an empty feed.
    Slicing by the caller's own cursor is both correct for concurrent
    clients and the same contract the managed path already had.
    """
    jobs = _external_processes()
    if not jobs:
        return None
    job = jobs[0]
    # name/account passed to _process_output_tail below: lets the fallback find this
    # job's own on-disk transcript when fd/1 is a dead pipe left by a previous server
    # process. That account is the legacy slot deliberately -- _external_processes() is
    # a machine-wide ps scan with no account context of its own (see _job_snapshot's
    # `external` flag), and JOBS[None] is where a detached run's log lands regardless of
    # whose migration.db it will read from.
    #
    # The PROGRESS fraction is a different question, and does have an answer:
    # job_admission's own table records which account admitted this exact pid (api_server's
    # migrate_start does, even though it never touches webui.py's Job class at all), so it
    # is looked up here rather than left at the legacy default. Confirmed live: a real,
    # healthy multi-hour migration read "--" for Progress and ETA the whole time it ran,
    # because nothing before this read the legacy ledger's empty fraction as though it
    # were this account's.
    try:
        pid_int = int(job["pid"])
        owner = next((r["account_id"] for r in job_admission.list_active()
                     if r.get("pid") == pid_int), None)
    except Exception:      # noqa: BLE001 - advisory only; the legacy default still works
        owner = None
    tail = _process_output_tail(job["pid"], job["name"], None)
    lines = tail[since:] if since < len(tail) else []
    pct, eta = _job_progress(job["name"], tail, job["elapsed"], owner, job.get("users"))
    return {
        "name": job["name"],
        "running": True,
        "rc": None,
        "elapsed": job["elapsed"],
        "total": len(tail),
        "lines": lines,
        "progressPct": pct,
        "etaSeconds": eta,
        "detached": True,
        "pid": job["pid"],
        "pids": [j["pid"] for j in jobs],
        # Which users this run is for, and since when -- so the run's detail can
        # show THIS run, not the whole account's ledger (live: 1.6M "expected"
        # items for a one-user run).
        "users": job.get("users") or [],
        "startedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - job["elapsed"])),
    }


def _job_snapshot(account_id: int | None, since: int,
                  want: str | None = None) -> dict:
    """/api/job's own logic, pulled out so it's callable without an HTTP
    request -- see the `external` field's own purpose below.

    external: true means this is NOT account_id's own job.
    _external_job_snapshot() is a system-wide ps scan with no concept of
    which account started what, so a job admitted under a DIFFERENT
    account shows up here identically to the caller's own (same "seed"/
    name, no account info at all). Confirmed live: a fresh account with
    nothing of its own running saw another account's real seed job here,
    Stop button included -- this flag is what lets a caller tell "mine"
    from "someone else's, merely detected by scanning the process table"
    apart, both for display (RunningNow.tsx's own account-attributed
    job_admission.py entry would otherwise duplicate this one) and for
    safety (Stop must not offer to kill a job this account never started).
    """
    snap = get_job(account_id).snapshot(since)
    external = False
    if not snap["running"]:
        ext = _external_job_snapshot(since)
        if ext is not None:
            snap = ext
            external = True
    snap["external"] = external
    # AFTER the external scan, not before it. In a freshly restarted process
    # JOBS starts empty, so the in-memory Job has no name and this comparison
    # short-circuited on the empty string -- the ps scan then supplied the
    # real name a few lines later, and the caller got it under whatever name
    # it had asked for. Which is the same wrong answer, arrived at through
    # the fix meant to prevent it.
    #
    # `want` is the job the caller asked about. There is one Job per account
    # and it is reused, so once a run finishes and the next one starts, this
    # object carries the NEW job's name, lines and elapsed. A poller watching
    # "reset target" was handed a freshly-started "seed": same shape,
    # plausible numbers, wrong job. Live, that reported a completed
    # 298,185-item deletion as a job that had been destroyed.
    #
    # The finished run is not lost: Job.start writes its transcript to a file
    # and saves a result JSON on completion, precisely so it survives the
    # object being reused. So answer from there.
    if want and (snap.get("name") or "") != want:
        running_now = snap["name"] if snap.get("running") else None
        saved = load_job_result(account_id, want)
        if saved:
            saved = dict(saved)
            saved.update({"live": False, "running": False,
                          "requested": want, "now_running": running_now})
            return saved
        return {"name": want, "requested": want, "live": False,
                "running": False, "rc": None, "lines": [], "unknown": True,
                "now_running": running_now,
                "error": f"no job named {want!r} has run for this account"}
    return snap


# ----------------------------------------------------------------------
# OAuth: the flow a non-technical admin can actually complete.
# ----------------------------------------------------------------------
_FLOWS: dict[str, object] = {}


def _oauth_config(settings):
    """The client secrets are the *vendor's*, created once -- not something a
    tenant admin ever has to make."""
    path = settings.oauth_client_secrets
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def oauth_status() -> dict:
    from config import Settings
    import oauth_store

    st = Settings()
    store = oauth_store.TokenStore(st.oauth_token_dir)
    return {
        "configured": _oauth_config(st) is not None,
        "client_secrets_path": st.oauth_client_secrets,
        "auth_mode": st.auth_mode,
        "source": store.describe("source"),
        "target": store.describe("target"),
    }


def oauth_begin(tenant: str, port: int) -> dict:
    from config import Settings, source_scopes, target_scopes
    import oauth_store

    st = Settings()
    cfg = _oauth_config(st)
    if not cfg:
        return {"ok": False, "error":
                f"no OAuth client secrets at {st.oauth_client_secrets} -- "
                f"create one OAuth client ID (Desktop or Web) in any GCP "
                f"project and save the JSON there. This is done once, by you, "
                f"not by each tenant."}
    scopes = (source_scopes(st) if tenant == "source" else target_scopes(st))
    redirect = f"http://localhost:{port}/oauth/callback"
    try:
        flow = oauth_store.build_flow(cfg, scopes, redirect)
        url = oauth_store.authorization_url(flow)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    _FLOWS[tenant] = flow
    return {"ok": True, "url": url}


def oauth_finish(tenant: str, full_url: str) -> dict:
    import oauth_store
    from config import Settings

    flow = _FLOWS.get(tenant)
    if flow is None:
        return {"ok": False, "error": "no sign-in in progress for that tenant"}
    try:
        flow.fetch_token(authorization_response=full_url)
        creds = flow.credentials
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}

    if not creds.refresh_token:
        # Without this the migration dies an hour in, when the access token
        # expires and there is nothing to renew it with.
        return {"ok": False, "error":
                "Google returned no refresh token. Remove this app's access at "
                "myaccount.google.com/permissions and try again."}

    account = domain = ""
    try:
        from googleapiclient.discovery import build as _build
        import google_auth_httplib2, httplib2
        http = google_auth_httplib2.AuthorizedHttp(creds, http=httplib2.Http(timeout=30))
        me = _build("drive", "v3", http=http, cache_discovery=False
                    ).about().get(fields="user").execute()
        account = (me.get("user") or {}).get("emailAddress", "")
        domain = account.split("@")[-1] if account else ""
    except Exception:  # noqa: BLE001 - identity is a nicety, not required
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)

    st = Settings()
    oauth_store.TokenStore(st.oauth_token_dir).save(
        tenant, oauth_store.credentials_to_dict(creds, account, domain))
    return {"ok": True, "account": account, "domain": domain}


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


def load_deploy_history() -> list[dict]:
    """Most recent first. Never raises -- a corrupt or absent history file
    means an empty list, not a broken Deploy tab."""
    try:
        with open(DEPLOY_HISTORY_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_deploy_history(records: list[dict]) -> None:
    tmp = DEPLOY_HISTORY_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(records, fh, indent=2)
    os.replace(tmp, DEPLOY_HISTORY_PATH)  # atomic on the same filesystem


def record_deploy_start(host: str, user: str, port: str, ui_port: str,
                        include_credentials: bool, commit: str) -> str:
    """Appends a new in-progress record and returns its id, used later to
    find and update it once the job finishes."""
    with _DEPLOY_HISTORY_LOCK:
        records = load_deploy_history()
        rec_id = f"{time.time():.6f}"
        records.insert(0, {
            "id": rec_id,
            "startedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "finishedAt": None,
            "host": host, "user": user, "port": port, "uiPort": ui_port,
            "includeCredentials": include_credentials,
            "commit": commit,
            "rc": None,
        })
        del records[_MAX_DEPLOY_HISTORY:]
        _save_deploy_history(records)
        return rec_id


def record_deploy_finish(rec_id: str, rc: int | None) -> None:
    with _DEPLOY_HISTORY_LOCK:
        records = load_deploy_history()
        for r in records:
            if r.get("id") == rec_id:
                r["rc"] = rc
                r["finishedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                break
        else:
            return  # record vanished (history trimmed mid-run) -- nothing to update
        _save_deploy_history(records)


_CONFIG_FIELDS = (
    ("source_domain", "SOURCE_DOMAIN", _DOMAIN_RE, "a domain like c.example.com"),
    ("target_domain", "TARGET_DOMAIN", _DOMAIN_RE, "a domain like a.example.com"),
    ("source_admin", "SOURCE_ADMIN", _EMAIL_RE, "a super-admin address in the source domain"),
    ("target_admin", "TARGET_ADMIN", _EMAIL_RE, "a super-admin address in the target domain"),
)


_HOST_INFO_CACHE: dict | None = None


def _primary_ip() -> str:
    """
    This machine's outbound-facing IP, without sending any traffic --
    connect() on a UDP socket only picks a local interface/route, no packet
    actually goes anywhere. Loopback fallback keeps this from ever raising.
    """
    import socket

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return "127.0.0.1"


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


def read_config(account_id: int | None = None) -> dict:
    """The tenant pair on screen -- this account's, not the box's.

    This read env.sh unconditionally, so a signed-in SaaS account saw the
    placeholder tenants the box happens to carry. Confirmed live: the header
    read "Source: c.example.com" for an account whose real source tenant is
    source.rohitrokaya.com.np with 200 users. It is the same fault
    _account_env() already fixes for the action buttons -- a signed-in
    tenant being shown, and acting on, another set of domains entirely --
    reappearing on the one line of chrome that is visible from every page.

    env.sh stays the fallback: a single-tenant box (and every install before
    accounts existed) has no tenant_configs row and is correctly described
    by it.
    """
    from wizard import load_env

    env = load_env(ENV_PATH)
    out = {field: env.get(key, "") for field, key, _, _ in _CONFIG_FIELDS}
    if account_id is None:
        return out
    try:
        from config import Settings

        st = Settings(account_id=account_id)
        for field, attr in (("source_domain", "source_domain"),
                            ("target_domain", "target_domain"),
                            ("source_admin", "source_admin"),
                            ("target_admin", "target_admin")):
            val = (getattr(st, attr, "") or "").strip()
            if val:
                out[field] = val
    except Exception:      # noqa: BLE001 - the header must never 500 a page
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    return out


def validate_config(body: dict) -> tuple[dict, str]:
    """Returns (clean, error). Empty error means every field is acceptable."""
    clean = {}
    for field, key, pattern, hint in _CONFIG_FIELDS:
        val = (body.get(field) or "").strip().lower()
        if not val:
            return {}, f"{field.replace('_', ' ')} is required — {hint}"
        if not pattern.match(val):
            return {}, f"{val!r} is not {hint}"
        clean[key] = val
    # An admin outside the domain it administers is the single most common
    # entry error here, and it fails much later with a confusing 401.
    for admin_key, domain_key, side in (("SOURCE_ADMIN", "SOURCE_DOMAIN", "source"),
                                        ("TARGET_ADMIN", "TARGET_DOMAIN", "target")):
        if not clean[admin_key].endswith("@" + clean[domain_key]):
            return {}, (f"{clean[admin_key]} is not in {clean[domain_key]} — the "
                        f"{side} admin must be an account in the {side} domain")
    if clean["SOURCE_DOMAIN"] == clean["TARGET_DOMAIN"]:
        return {}, "source and target domains must differ"
    return clean, ""


_DEPLOY_ENV_KEYS = {"host": "DEPLOY_HOST", "user": "DEPLOY_USER",
                    "port": "DEPLOY_PORT", "key": "DEPLOY_KEY",
                    "ui_port": "DEPLOY_UI_PORT"}


def read_deploy_config() -> dict:
    """
    The VPS connection details Deploy last used, if any.

    Previously these lived only in the browser's in-memory JS state (`dep`)
    -- gone on every page reload, and never available at all from the SPA,
    which had no deploy UI. Persisted the same way source/target domain
    config already is: KEY=VALUE pairs in env.sh, so "add my VPS once" and
    "the UI already knows it next time" are the same file.
    """
    from wizard import load_env

    env = load_env(ENV_PATH)
    return {
        "host": env.get("DEPLOY_HOST", ""),
        "user": env.get("DEPLOY_USER", "root"),
        "port": env.get("DEPLOY_PORT", "22"),
        "key": env.get("DEPLOY_KEY", ""),
        "ui_port": env.get("DEPLOY_UI_PORT", "8080"),
    }


def validate_deploy_config(body: dict) -> tuple[dict, str]:
    """
    Returns (env-var pairs to persist, error). Empty error means acceptable.

    Reuses deploy_remote.validate() rather than re-deriving the host/user
    patterns here -- the same check /api/deploy itself relies on before
    ever shelling out to rsync/ssh.
    """
    import deploy_remote

    host = (body.get("host") or "").strip()
    user = (body.get("user") or "root").strip()
    key = (body.get("key") or "").strip()
    try:
        port = int(body.get("port") or 22)
        ui_port = int(body.get("ui_port") or 8080)
    except (TypeError, ValueError):
        return {}, "port must be a number"
    err = deploy_remote.validate(host, user, port, key)
    if err:
        return {}, err
    return {"DEPLOY_HOST": host, "DEPLOY_USER": user, "DEPLOY_PORT": str(port),
            "DEPLOY_KEY": key, "DEPLOY_UI_PORT": str(ui_port)}, ""


def write_config_raw(pairs: dict) -> None:
    """Merge arbitrary KEY=VALUE pairs into env.sh and the live environment."""
    from wizard import load_env

    env = load_env(ENV_PATH)
    env.update(pairs)
    lines = [f"export {k}={v}" for k, v in sorted(env.items())]
    with open(ENV_PATH, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    for k, v in pairs.items():
        os.environ[k] = v


def write_config(clean: dict) -> None:
    """Merge into env.sh, preserving anything setup.sh wrote (SA emails, key
    paths, tunables) so saving the form never silently discards them."""
    from wizard import load_env

    env = load_env(ENV_PATH)
    env.update(clean)
    env.setdefault("MIGRATION_DB", os.path.join(os.path.dirname(ENV_PATH), "migration.db"))
    env.setdefault("SCRATCH_DIR", os.path.join(os.path.dirname(ENV_PATH), "scratch"))
    lines = [f"export {k}={v}" for k, v in sorted(env.items())]
    with open(ENV_PATH, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    # So the running process picks the values up without a restart.
    for k, v in clean.items():
        os.environ[k] = v
    _invalidate_all()


# ----------------------------------------------------------------------
# Credential upload
#
# The files themselves cannot be created by any API (see UPLOADS below), so
# the least this can do is take the file, check it is the right one, and put
# it in the right place with the right permissions. Getting those three things
# wrong by hand is most of the setup pain.
# ----------------------------------------------------------------------
MAX_UPLOAD = 256 * 1024          # these files are ~2-5 KB; anything larger is a mistake


def _check_oauth_client(data: dict) -> str:
    root = data.get("installed") or data.get("web")
    if not root:
        if data.get("type") == "service_account":
            return ("that is a service-account key, not an OAuth client. The "
                    "OAuth client JSON has an \"installed\" or \"web\" section "
                    "and comes from APIs & Services -> Credentials -> Create "
                    "credentials -> OAuth client ID.")
        return ('not an OAuth client file — expected an "installed" or "web" key')
    for field in ("client_id", "client_secret", "auth_uri", "token_uri"):
        if not root.get(field):
            return f"OAuth client JSON is missing {field}"
    return ""


def _check_sa_key(data: dict) -> str:
    if data.get("type") != "service_account":
        if data.get("installed") or data.get("web"):
            return ("that is an OAuth client file, not a service-account key. "
                    "The key comes from IAM & Admin -> Service Accounts -> "
                    "Keys -> Add key -> Create new key -> JSON.")
        return 'not a service-account key — expected "type": "service_account"'
    for field in ("client_email", "private_key", "client_id", "project_id"):
        if not data.get(field):
            return f"service-account key is missing {field}"
    if "PRIVATE KEY" not in data.get("private_key", ""):
        return "the private_key field does not contain a PEM private key"
    return ""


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


def upload_credential(kind: str, content: str) -> dict:
    """Validate an uploaded credential file and store it mode 0600."""
    import stat as _stat

    from config import Settings

    spec = UPLOADS.get(kind)
    if not spec:
        return {"ok": False, "error": f"unknown upload kind {kind!r}"}
    if not content or not content.strip():
        return {"ok": False, "error": "the file is empty"}
    if len(content) > MAX_UPLOAD:
        return {"ok": False, "error": "that file is far too large to be a credential"}
    try:
        data = json.loads(content)
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"not valid JSON ({exc.msg} at line {exc.lineno})"}
    if not isinstance(data, dict):
        return {"ok": False, "error": "expected a JSON object"}

    # Uploading the wrong one of these two files is easy and the resulting
    # runtime error is unrecognisable, so name the mistake here instead.
    err = spec["check"](data)
    if err:
        return {"ok": False, "error": err}

    path = spec["path"](Settings())
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    os.chmod(parent, _stat.S_IRWXU)                     # 0700

    # Keep the previous credential before replacing it. Uploading into the
    # wrong slot is a one-click mistake and the file being replaced may be the
    # only copy on this machine; a stamped backup makes that recoverable
    # instead of final. (Learned the hard way -- an overwrite during testing
    # destroyed the only copy of a real key.)
    backup = ""
    if os.path.exists(path) and os.path.getsize(path) > 0:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = f"{path}.{stamp}.bak"
        try:
            with open(path, "rb") as src, open(backup, "wb") as dst:
                dst.write(src.read())
            os.chmod(backup, _stat.S_IRUSR | _stat.S_IWUSR)
        except OSError:
            backup = ""

    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.chmod(path, _stat.S_IRUSR | _stat.S_IWUSR)       # 0600

    detail = ""
    if kind == "oauth_client":
        root = data.get("installed") or data.get("web")
        detail = root.get("client_id", "")[:32]
    else:
        detail = data.get("client_email", "")
    _invalidate_all()
    msg = f"saved {spec['label']} to {path} (mode 0600)"
    if backup:
        msg += f"; previous file kept as {os.path.basename(backup)}"
    return {"ok": True, "path": path, "detail": detail,
            "backup": backup, "msg": msg}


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


def set_run_mode(mode: str) -> dict:
    """Switch what this run is for; persisted the same way as AUTH_MODE."""
    from wizard import RUN_MODES

    if mode not in RUN_MODES:
        return {"ok": False, "error": f"unknown run mode {mode!r}"}
    write_config_raw({"RUN_MODE": mode})
    _invalidate_all()
    return {"ok": True, "run_mode": mode,
            "msg": f"this run is now: {RUN_MODES[mode]['label']}"}


def set_auth_mode(mode: str) -> dict:
    """
    Switch credential mode and persist it.

    Written to env.sh *and* os.environ: Settings reads AUTH_MODE at
    construction, and every request builds a fresh Settings, so the change
    takes effect on the next poll rather than needing a restart.
    """
    if mode not in AUTH_MODES:
        return {"ok": False, "error": f"unknown auth mode {mode!r}"}
    write_config_raw({"AUTH_MODE": mode})
    _invalidate_all()
    return {"ok": True, "auth_mode": mode,
            "msg": f"credential mode set to {AUTH_MODES[mode]['label']}"}


def inspect_credential(kind: str) -> dict:
    """
    What is actually in the file on disk.

    "Present" is not the same as "usable". A file can arrive by scp, rsync or
    setup.sh without ever passing through the upload validator, and the two
    credential JSONs are easy to confuse. This re-reads and re-checks whatever
    is there now, and surfaces the fields that matter -- in particular the
    numeric **Client ID**, which is what step 5 needs pasted into the Admin
    Console and which is otherwise buried in the file.
    """
    from config import Settings

    spec = UPLOADS.get(kind)
    if not spec:
        return {"present": False, "valid": False, "error": f"unknown kind {kind!r}"}

    path = spec["path"](Settings())
    info = {"path": path, "present": False, "valid": False, "error": "", "detail": {}}
    if not (os.path.exists(path) and os.path.getsize(path) > 0):
        return info
    info["present"] = True

    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        info["error"] = f"unreadable: {exc}"
        return info
    if not isinstance(data, dict):
        info["error"] = "expected a JSON object"
        return info

    err = spec["check"](data)
    if err:
        info["error"] = err
        return info

    info["valid"] = True
    if kind == "oauth_client":
        root = data.get("installed") or data.get("web")
        info["detail"] = {
            "client_id": root.get("client_id", ""),
            "type": "installed" if data.get("installed") else "web",
            "project_id": root.get("project_id", ""),
        }
    else:
        info["detail"] = {
            "client_email": data.get("client_email", ""),
            # The 21-digit uniqueId, NOT the email -- this is the string the
            # Admin Console's domain-wide delegation screen asks for.
            "client_id": data.get("client_id", ""),
            "project_id": data.get("project_id", ""),
        }
    return info


def uploads_status() -> dict:
    out = {kind: inspect_credential(kind) for kind in UPLOADS}

    # One service account in both slots is *allowed*, not broken: delegation is
    # authorised per domain, so the same Client ID can be granted the source
    # scopes in one Admin Console and the target scopes in the other. Say what
    # it implies rather than calling it an error -- but do flag it, because it
    # is also exactly what an accidental upload into the wrong slot looks like.
    src, tgt = out.get("source_key", {}), out.get("target_key", {})
    if src.get("valid") and tgt.get("valid"):
        a = (src.get("detail") or {}).get("client_email", "")
        b = (tgt.get("detail") or {}).get("client_email", "")
        if a and a == b:
            for side in (src, tgt):
                side["warning"] = (
                    f"Both slots hold the same service account ({a}). That works "
                    f"if you authorise this one Client ID in BOTH Admin Consoles, "
                    f"each with its own scope line — but it means a single "
                    f"credential can read the source and write the target. If you "
                    f"meant to use a separate account per tenant, one of these is "
                    f"in the wrong slot."
                )
    return out


def live_check(kind: str) -> dict:
    """
    Does this credential actually work?

    Structural validity says the file is well formed; it says nothing about
    whether Google will accept it. This mints a real token and makes one API
    call as the tenant's admin, which is the only thing that distinguishes
    "valid JSON" from "delegation is granted and the account is reachable".

    Deliberately on demand: it takes seconds and must never run on a poll.
    """
    if kind == "oauth_client":
        return {"ok": False,
                "error": "an OAuth client cannot be tested without a sign-in — "
                         "use 'Connect tenant' below, which is the real test"}

    info = inspect_credential(kind)
    if not info["present"]:
        return {"ok": False, "error": "no file uploaded yet"}
    if not info["valid"]:
        return {"ok": False, "error": info["error"]}

    tenant = "source" if kind == "source_key" else "target"

    from config import Settings

    st = Settings()
    admin = st.source_admin if tenant == "source" else st.target_admin
    if not admin:
        return {"ok": False,
                "error": f"set the {tenant} admin address in step 2 first — a "
                         f"delegated call has to be made as a real user"}
    try:
        from auth import AuthManager

        ok, msg = AuthManager(st).verify_delegation(tenant, admin)
    except (ImportError, AttributeError) as exc:
        # Not a credential problem. Seen live as "module
        # 'googleapiclient.discovery_cache' has no attribute 'get_static_doc'"
        # after a virtualenv under /tmp was partially deleted by the OS's
        # temp-file cleaner. Reporting that as a failed key sends someone to
        # regenerate credentials that were never at fault.
        return {"ok": False, "environment": True,
                "error": f"the Google client library in this environment is "
                         f"broken, so the key could not be tested: {exc}. "
                         f"Reinstall it (pip install -r requirements.txt) and "
                         f"try again — this says nothing about the key itself."}
    except Exception as exc:  # noqa: BLE001 - shown to the operator verbatim
        return {"ok": False, "error": str(exc)[:400]}

    if ok:
        return {"ok": True,
                "msg": f"minted a token and called Drive as {admin} — this key "
                       f"works and delegation is granted"}

    # The three failures here need opposite fixes, so name them apart.
    low = msg.lower()
    if "unauthorized_client" in low:
        hint = ("the key is fine but its Client ID is not authorised in the "
                f"{tenant} Admin Console, or the scope line was pasted "
                "incompletely — see step 5")
    elif "invalid_grant" in low or "not found" in low:
        hint = f"{admin} does not exist in that domain"
    elif "active session is invalid" in low:
        hint = (f"{admin} is unreachable — suspended, awaiting a login "
                f"challenge, or the tenant's trial has expired")
    else:
        hint = msg[:220]
    return {"ok": False, "error": hint}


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


def _seedable_services() -> list[str]:
    """seed_sandbox.SEEDABLE, read out of the source.

    Parsed rather than imported: seed_sandbox pulls in the Google client
    libraries at module level and this process has no reason to. AST rather
    than a regex, so a reformatted tuple still resolves.
    """
    import ast as _ast

    path = os.path.join(HERE, "data-generator", "seed_sandbox.py")
    tree = _ast.parse(open(path, encoding="utf-8").read())
    for node in tree.body:
        if isinstance(node, _ast.Assign) and any(
                getattr(t, "id", "") == "SEEDABLE" for t in node.targets):
            return [str(e.value) for e in node.value.elts]  # type: ignore[attr-defined]
    raise RuntimeError("SEEDABLE not found in seed_sandbox.py")


def _seed_env(st, account_id: int | None) -> dict:
    """The child environment every seeder run gets: sandbox mode, and -- for a
    SaaS account -- its own tenant and ledger overlaid on env.sh."""
    env = gcloud_env()
    # Set here rather than asking the operator to export it: the value carries
    # no judgement, the typed domain above is what actually gates this.
    env["SANDBOX_MODE"] = "true"
    if account_id is not None:
        env.update(SOURCE_DOMAIN=st.source_domain, SOURCE_ADMIN=st.source_admin,
                   SOURCE_SA_KEY=st.source_sa_key, MIGRATION_DB=st.db_path)
        # TARGET_DOMAIN too, even though the seeder never writes to the
        # target: it names every row of the identity map
        # `<localpart>@{settings.target_domain}`. Overlaying only the source
        # left that read falling through to env.sh's global placeholder, so a
        # 201-user seed of source.rohitrokaya.com.np produced 201 rows
        # pointing at a.example.com -- a domain in no part of this migration.
        # Loading that map would have aimed provision-users and the whole
        # migration at accounts that cannot exist.
        env.update(TARGET_DOMAIN=st.target_domain, TARGET_ADMIN=st.target_admin)
    return env


def seed_argv(body: dict, account_id: int | None = None) -> tuple[list[str], dict, str]:
    """Build the seeder command, or return why it must not run.

    account_id=None (every caller before this parameter existed) reads the
    domain/env exactly as before, from Settings()/env.sh. Set, it reads
    that account's own tenant_configs row instead, and overlays the
    matching SOURCE_*/MIGRATION_DB env vars onto the child process -- seed_
    sandbox.py itself reads some of these straight from os.environ rather
    than through a Settings object (see data-generator/seed_sandbox.py),
    so the override has to happen at the environment, not just the domain
    check below.
    """
    from config import Settings

    st = Settings(account_id=account_id)
    domain = (st.source_domain or "").strip().lower()
    typed = (body.get("confirm_domain") or "").strip().lower()

    if not domain:
        return [], {}, "set the source domain in step 2 first"
    if not typed:
        return [], {}, f"type the source domain ({domain}) to confirm"
    if typed != domain:
        # The single most dangerous slip is aiming this at the target tenant,
        # or at a real one. An exact match is the only accepted answer.
        target = (st.target_domain or "").strip().lower()
        extra = (" — that is the TARGET domain, which must never be seeded"
                 if typed and typed == target else "")
        return [], {}, f"{typed!r} does not match the source domain {domain!r}{extra}"

    import domain_guard

    trim = bool(body.get("trim_filler"))
    refusal = domain_guard.refuse_reason(domain, "Deleting filler from" if trim else "Seeding")
    if refusal:
        return [], {}, refusal

    per = body.get("external_owned_per_user")
    if per not in (None, "", 0, "0"):
        # Files owned OUTSIDE the source org, shared into its users
        # (seed_external_shares.py). They are written as the TARGET admin, so
        # the target has to be a declared sandbox as well.
        try:
            n = int(per)
        except (TypeError, ValueError):
            return [], {}, f"external_owned_per_user must be a whole number, got {per!r}"
        if n < 1:
            return [], {}, "external_owned_per_user must be at least 1"
        refusal = domain_guard.refuse_reason((st.target_domain or "").strip().lower(), "Seeding")
        if refusal:
            return [], {}, refusal
        argv = [PY, "seed_external_shares.py", "--confirm-domain", domain, "--per-user", str(n)]
        users = (body.get("users") or "").strip()
        if users:
            argv += ["--users", users]
        env = _seed_env(st, account_id)
        env["TARGET_SA_KEY"] = st.target_sa_key
        return argv, env, ""

    if trim:
        # Its own, narrow command: the seeder's --trim-filler removes filler
        # files (and only those) from accounts above their share, and nothing
        # else in this function applies to it. A PREVIEW unless trim_apply --
        # deleting is never the default. Few workers, on purpose: it runs
        # beside a fill, and most accounts need nothing more than one read.
        argv = [PY, "seed_sandbox.py", "--confirm-domain", domain, "--yes",
                "--trim-filler", "--workers", "4"]
        if body.get("trim_apply"):
            argv.append("--trim-apply")
        users = (body.get("users") or "").strip()
        bad = [u for u in (x.strip() for x in users.split(",")) if "@" in u]
        if bad:
            return [], {}, "users must be localparts, not addresses: " + ", ".join(bad)
        argv += ["--users", users] if users else ["--all-users"]
        return argv, _seed_env(st, account_id), ""

    scale = (body.get("scale") or "medium").strip().lower()
    if scale not in SEED_SCALES:
        return [], {}, f"unknown scale {scale!r}"

    argv = [PY, "seed_sandbox.py", "--confirm-domain", domain, "--scale", scale]
    # Write the identity map where init-db actually reads it.
    #
    # The seeder runs with cwd=<root>/data-generator (see the /api/seed
    # handler), so its default relative --identities-out landed in
    # data-generator/identities.csv. The "Create database + load identities"
    # action runs from <root> and reads <root>/identities.csv. Nothing
    # connected the two, so after a 201-user seed that button silently
    # loaded a ten-row file left over from an unrelated tenant pair
    # (c.anupam-poudel.com.np), and the wizard would have reported step 4
    # done with an identity map for a migration that is not this one.
    argv += ["--identities-out", os.path.join(HERE, "identities.csv")]
    # --yes skips the seeder's interactive "long run?" prompt. In this subprocess
    # stdin is inherited (or DEVNULL, see Job.start), so input() would block
    # forever and the run would seed nothing. The typed-domain gate above is the
    # safety this replaces; the CLI keeps its prompt for terminal use.
    argv.append("--yes")
    if body.get("create_users"):
        argv.append("--create-users")
    if body.get("fixtures_only"):
        argv.append("--fixtures-only")
    only = body.get("only")
    if only:
        # Top up one service on an existing corpus rather than reseeding --
        # what a chat backfill needs once the Chat app stops 404ing.
        #
        # Validated against the seeder's OWN list, imported rather than
        # retyped: a second copy here would let this endpoint accept a name
        # the child then rejects, and the operator would see a job that
        # started and immediately died.
        try:
            wanted = [x.strip().lower()
                      for x in str(only).split(",") if x.strip()]
            names = _seedable_services()
            unknown = [x for x in wanted if x not in names]
            if unknown:
                return [], {}, (f"unknown service(s): {', '.join(unknown)}. "
                                f"Choose from {', '.join(names)}.")
            if not wanted:
                return [], {}, "only was given with no services"
            argv += ["--only", ",".join(wanted)]
        except Exception as exc:  # noqa: BLE001
            return [], {}, f"could not validate services: {str(exc)[:120]}"

    big = body.get("big_file_mb")
    if big:
        # The >25 MB attachment case, which is what a real tenant's large
        # attachments become: Gmail uploads them to Drive and sends a link.
        try:
            n = int(big)
        except (TypeError, ValueError):
            return [], {}, f"big_file_mb must be a number, got {big!r}"
        if n > 0:
            argv += ["--big-file-mb", str(n)]
    if body.get("groups"):
        # Advertised by seed_scopes_payload as a capability of this seeder,
        # with its scope, since before this endpoint could pass it -- so the
        # page said groups were possible and no seed started from it could
        # ever create one. A tenant seeded here had no groups, and therefore
        # no group-typed Drive ACLs either: the corpus skips group shares
        # when the list is empty rather than granting to an address that
        # does not exist.
        #
        # Not gated on the scope here. seed_sandbox already prints why it
        # skipped and carries on with the rest of the seed, which is a
        # better answer than an endpoint refusing a run for one optional
        # feature -- and seed_scopes_payload already shows whether the
        # grant is live, next to the checkbox.
        argv.append("--groups")
    if body.get("create_until_full"):
        # Generates and creates accounts one at a time until the Directory
        # API itself refuses one -- the empirical stand-in for
        # --fit-to-licenses when the Reports API is lagging (a low-usage
        # tenant can go days without current data). seed_sandbox.py itself
        # refuses to combine this with --all-users/--fit-to-licenses.
        argv.append("--create-until-full")
    # Limit the seed to named users. The seeder has always supported this;
    # the endpoint did not, so the only seed reachable from the UI was the
    # whole tenant -- 200 users here, days rather than hours, which makes
    # "seed, then check the change I just made" impossible to do from the
    # product. A bounded seed is the common case, not the exotic one.
    # A cohort file (data-generator/cohorts/<name>.json: fableplan2 P2.4) names the users, their sizes and
    # fixtures, so it replaces `users`. A bare name only: no path from the caller reaches the command line.
    cohort = (body.get("cohort") or "").strip()
    if cohort:
        if not re.fullmatch(r"[a-z0-9_-]{1,40}", cohort):
            return [], {}, "cohort must be a file name from data-generator/cohorts/ (letters, digits, - and _)"
        path = os.path.join(HERE, "data-generator", "cohorts", cohort + ".json")
        if not os.path.isfile(path):
            return [], {}, f"no cohort file data-generator/cohorts/{cohort}.json"
        argv += ["--cohort", path]
    # A profile (data-generator/profiles/<name>.json, P4.2): N new users shaped like it, made first with
    # create_users. Bare names and numbers only, like the cohort.
    profile = (body.get("profile") or "").strip()
    if profile:
        if not re.fullmatch(r"[a-z0-9_-]{1,40}", profile):
            return [], {}, "profile must be a file name from data-generator/profiles/ (letters, digits, - and _)"
        path = os.path.join(HERE, "data-generator", "profiles", profile + ".json")
        if not os.path.isfile(path):
            return [], {}, f"no profile file data-generator/profiles/{profile}.json"
        try:
            n, seed_no, share = int(body.get("profile_users")), int(body.get("seed_number") or 0), float(body.get("mail_share") or 1)
        except (TypeError, ValueError):
            return [], {}, "profile_users and seed_number must be whole numbers, mail_share a number"
        if not (1 <= n <= 300 and 0 < share <= 1):
            return [], {}, "profile_users must be 1..300 and mail_share in (0, 1]"
        argv += ["--profile", path, "--users", str(n), "--seed", str(seed_no), "--mail-share", f"{share:g}"]
        if body.get("upload_mb_per_sec"):
            argv += ["--upload-mb-per-sec", f"{float(body['upload_mb_per_sec']):g}"]
        if body.get("max_hours"):
            argv += ["--max-hours", f"{float(body['max_hours']):g}"]
        return argv, _seed_env(st, account_id), ""
    users = (body.get("users") or "").strip()      # with a cohort: narrows it to these members
    if users:
        # Localparts only: an address would silently seed nothing, and the
        # seeder's own error for that is deep inside a Directory lookup.
        bad = [u for u in (x.strip() for x in users.split(",")) if "@" in u]
        if bad:
            return [], {}, ("users must be localparts, not addresses: "
                            + ", ".join(bad))
        argv += ["--users", users]
    if body.get("all_users"):
        # Seeds every account that already exists in the tenant -- the real
        # headcount via the Directory API, not a fixed 5. seed_sandbox.py
        # itself refuses to combine this with --users/--fit-to-licenses;
        # neither is exposed through this endpoint, so nothing more to guard.
        argv.append("--all-users")
    if body.get("reset"):
        argv.append("--reset")
    if body.get("solo"):
        argv.append("--solo")
    # Shared drives belong to no user, so the per-user seed never creates one
    # and shared_drives.py has nothing to migrate without them. This was
    # opt-in, and the result was a 200-user corpus with none: the caller
    # simply did not pass the field. The seeder's own default covers it now
    # (see DEFAULT_SHARED_DRIVES), so omitting it here means "use that"
    # rather than "none" -- and 0 still explicitly disables.
    sd = body.get("shared_drives")
    if sd in (0, "0"):
        argv += ["--shared-drives", "0"]       # omitted would mean the seeder's default, not none
    elif sd not in (None, "", False):
        try:
            n_sd = int(sd)
        except (TypeError, ValueError):
            return [], {}, f"shared_drives must be a whole number, got {sd!r}"
        if n_sd < 1:
            return [], {}, "shared_drives must be at least 1"
        argv += ["--shared-drives", str(n_sd)]
    # Parallel users. Blank means "size it to this machine" -- seed_sandbox
    # asks resources.recommend(), which budgets memory per worker and is the
    # right default. An override exists because that budget is deliberately
    # conservative and an operator watching a run may know better.
    #
    # Ceiling derived, never hardcoded: a seed worker costs real memory
    # (~101 MB measured), so the cap follows the machine's own recommendation
    # rather than a number that goes stale next time the box changes. Twice
    # the recommendation is the most that has ever been reasonable; beyond
    # that the kernel kills the seed hours in, which is strictly worse than
    # seeding slowly.
    workers = body.get("workers")
    if workers not in (None, "", 0, "0"):
        try:
            n = int(workers)
        except (TypeError, ValueError):
            return [], {}, f"workers must be a whole number, got {workers!r}"
        if n < 1:
            return [], {}, "workers must be at least 1"
        try:
            import resources
            rec = resources.recommend()
            safe = int(rec.get("seed_workers") or 1)
        except Exception:      # noqa: BLE001 - never block a seed on the probe
            safe = n
        ceiling = max(safe * 2, 1)
        if n > ceiling:
            return [], {}, (
                f"{n} workers is more than this machine can hold. It sizes "
                f"itself to {safe} ({rec.get('seed_reason') or 'memory'}), "
                f"and {ceiling} is the most this will accept -- past that the "
                f"kernel kills the seed part-way through, which costs more "
                f"than seeding slowly.")
        argv += ["--workers", str(n)]

    # Prefix for generated usernames. A deleted Workspace address stays
    # taken for 20 days, so a wipe-and-recreate that reuses the fixed
    # GENERATED_LOCALPARTS list fails with "Entity already exists" until the
    # deletions age out. It also makes a run identifiable afterwards.
    prefix = (body.get("localpart_prefix") or "").strip()
    if prefix:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,15}", prefix):
            return [], {}, (
                f"{prefix!r} is not a usable username prefix -- letters, "
                "digits, dot, dash and underscore only, starting with a "
                "letter or digit, at most 16 characters.")
        argv += ["--localpart-prefix", prefix]

    target_gb = body.get("target_gb_per_user")
    fill_until_full = bool(body.get("fill_until_full"))
    if fill_until_full and target_gb:
        return [], {}, ("fill_until_full and target_gb_per_user are two "
                        "different targets -- pick one")
    if target_gb:
        try:
            argv += ["--target-gb-per-user", str(float(target_gb))]
        except (TypeError, ValueError):
            return [], {}, "target_gb_per_user must be a number"
    if fill_until_full:
        argv.append("--fill-until-full")
        fill_percent = body.get("fill_percent")
        if fill_percent is not None:
            try:
                pct = float(fill_percent)
            except (TypeError, ValueError):
                return [], {}, "fill_percent must be a number"
            if not (0 < pct <= 100):
                return [], {}, "fill_percent must be between 0 and 100"
            argv += ["--fill-percent", str(pct)]

    # top-up-only: skip every seeding step, just check/top up storage toward
    # target_gb_per_user or fill_until_full. Only meaningful with a target,
    # so it is rejected without one rather than silently doing nothing.
    if body.get("top_up_only"):
        if not (target_gb or fill_until_full):
            return [], {}, ("top_up_only needs target_gb_per_user or "
                            "fill_until_full to top up toward")
        argv.append("--top-up-only")

    # fit-to-licenses: seed up to the tenant's available Workspace seats.
    if body.get("fit_to_licenses"):
        argv.append("--fit-to-licenses")

    # The external collaborator every cross-domain share, invite and mail
    # points at. Validated as an address so a typo does not become a grant
    # to a malformed principal Drive would reject mid-run.
    ext = (body.get("external_email") or "").strip()
    if ext:
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", ext):
            return [], {}, f"external_email is not an address: {ext!r}"
        argv += ["--external-email", ext]

    # Per-user message and event counts. Blank means "scale with --scale".
    for field, flag in (("mail", "--mail"), ("events", "--events")):
        val = body.get(field)
        if val not in (None, ""):
            try:
                n = int(val)
            except (TypeError, ValueError):
                return [], {}, f"{field} must be a whole number, got {val!r}"
            if n < 0:
                return [], {}, f"{field} cannot be negative"
            argv += [flag, str(n)]

    # edge-cases: the full awkward-corpus set on user 1, everyone, or nobody.
    edge = (body.get("edge_cases") or "").strip()
    if edge:
        if edge not in ("first", "all", "none"):
            return [], {}, ("edge_cases must be first, all or none, got "
                            f"{edge!r}")
        argv += ["--edge-cases", edge]

    return argv, _seed_env(st, account_id), ""


def _user_args(body: dict) -> list[str]:
    """`users` (a list, or one comma-separated string, of SOURCE addresses) as
    --user flags. Both reset scripts already take them; resetting only the
    users under test is minutes where a whole tenant is hours."""
    users = body.get("users") or []
    if isinstance(users, str):
        users = users.split(",")
    out: list[str] = []
    for u in users:
        if str(u).strip():
            out += ["--user", str(u).strip()]
    return out


def reset_target_argv(body: dict, account_id: int | None = None) -> tuple[list[str], dict, str]:
    """
    Build the reset_target command, or return why it must not run.

    Mirrors seed_argv exactly, pointed at the other tenant: reset_target.py's
    own guard (assert_sandbox) needs SANDBOX_MODE=true and an exact,
    case-insensitive match on TARGET_DOMAIN, and refuses outright if target
    and source are ever the same domain. The typed-domain check here is a
    convenience that fails fast with a specific message; the guard that
    actually matters runs again inside reset_target.py itself regardless.
    """
    from config import Settings

    st = Settings(account_id=account_id)
    domain = (st.target_domain or "").strip().lower()
    source = (st.source_domain or "").strip().lower()
    typed = (body.get("confirm_domain") or "").strip().lower()

    if not domain:
        return [], {}, "set the target domain in step 2 first"
    if not typed:
        return [], {}, f"type the target domain ({domain}) to confirm"
    if typed != domain:
        extra = (" — that is the SOURCE domain, which this would never touch, "
                "but it is also not the target" if typed and typed == source else "")
        return [], {}, f"{typed!r} does not match the target domain {domain!r}{extra}"
    if account_id is not None and not source:
        return [], {}, "set the source domain in step 2 first"

    import domain_guard

    refusal = domain_guard.refuse_reason(domain)
    if refusal:
        return [], {}, refusal

    argv = [PY, "reset_target.py", "--confirm-domain", domain, "--yes"]
    # Optional and additive: omitting it keeps today's full-wipe default
    # (reset_target.py's own --services default is all four services), so
    # this never changes behavior for a caller that does not know about it.
    services = body.get("services")
    if services:
        argv += ["--services", services if isinstance(services, str) else ",".join(services)]
    argv += _user_args(body)
    env = gcloud_env()
    env["SANDBOX_MODE"] = "true"
    if account_id is not None:
        # The child uses the source domain for its guards and Gmail search.
        # The source key and admin too: the task cleanup reads the source's titles (_delete_migrated_tasks).
        # Without them it looked for keys/source-sa.json, failed on every reset, and c07's stale copies outlived
        # them all (err:tasks.untitled, VM, 29 Nov 2026).
        env.update(SOURCE_DOMAIN=source, TARGET_DOMAIN=st.target_domain, TARGET_ADMIN=st.target_admin,
                   TARGET_SA_KEY=st.target_sa_key, MIGRATION_DB=st.db_path,
                   SOURCE_SA_KEY=st.source_sa_key, SOURCE_ADMIN=st.source_admin)
    return argv, env, ""


def wipe_target_argv(body: dict, account_id: int | None = None) -> tuple[list[str], dict, str]:
    """
    Build the wipe_target command, or return why it must not run.

    reset_target empties the seeded *data*; this deletes the target
    ACCOUNTS provisioning created. After a real run the target holds a user
    per source identity, and leaving them behind makes the next rehearsal's
    fidelity check meaningless -- provisioning skips the users that already
    exist and the copy lands on top of the previous one.

    Same typed-domain gate and the same three-deep guard as reset_target:
    the domain compared against comes from Settings(), never the body, and
    wipe_target.py re-runs reset_target.assert_sandbox() itself regardless
    of what this decides. --apply is passed because a UI button that
    reports without doing anything is the one thing nobody wants twice.
    """
    argv, env, err = reset_target_argv(body, account_id)
    if err:
        return [], {}, err
    # reset_target_argv already validated the domain and built the env; only
    # the script and its flags differ.
    domain = argv[argv.index("--confirm-domain") + 1]
    # Deliberately NOT --account-id, even though wipe_target.py accepts one.
    # The env above already points MIGRATION_DB at that account's ledger,
    # and control_plane_db._db_path() is Settings().db_path -- so a child
    # told to resolve an account follows MIGRATION_DB into the per-account
    # ledger looking for tenant_configs, a table that only exists in the
    # control-plane database. Live, that is exactly how this failed:
    #   sqlite3.OperationalError: no such table: tenant_configs
    # The env carries both domains, the target credentials and the ledger.
    argv = [PY, "wipe_target.py", "--confirm-domain", domain, "--apply"]
    return argv, env, ""


def wipe_source_argv(body: dict, account_id: int | None = None) -> tuple[list[str], dict, str]:
    """Delete the SOURCE tenant's users -- the corpus being migrated.

    Separate from wipe_target_argv rather than a flag on it, because these
    two are not variations of one action. Emptying the target is routine
    between rehearsals; emptying the source destroys what the migration
    exists to move, and is only ever right when reseeding under different
    usernames, where the old accounts must be gone rather than merely
    emptied.

    The typed domain is therefore the SOURCE domain, so muscle memory from
    the target button cannot fire this one.
    """
    from config import Settings

    st = Settings(account_id=account_id)
    domain = (st.source_domain or "").strip().lower()
    typed = (body.get("confirm_domain") or "").strip().lower()

    if not domain:
        return [], {}, "set the source domain in step 2 first"
    if not typed:
        return [], {}, f"type the source domain ({domain}) to confirm"
    if typed != domain:
        target = (st.target_domain or "").strip().lower()
        extra = (" -- that is the TARGET domain; this button deletes the "
                 "SOURCE corpus" if typed and typed == target else "")
        return [], {}, f"{typed!r} does not match the source domain {domain!r}{extra}"

    import domain_guard

    refusal = domain_guard.refuse_reason(domain)
    if refusal:
        return [], {}, refusal

    argv = [PY, "wipe_target.py", "--side", "source",
            "--confirm-domain", domain, "--apply"]
    env = gcloud_env()
    env["SANDBOX_MODE"] = "true"
    if account_id is not None:
        env.update(SOURCE_DOMAIN=st.source_domain, SOURCE_ADMIN=st.source_admin,
                   SOURCE_SA_KEY=st.source_sa_key, TARGET_DOMAIN=st.target_domain,
                   MIGRATION_DB=st.db_path)
    return argv, env, ""


def resolve_target_account(caller_id: int | None,
                           requested) -> tuple[int | None, str]:
    """Which account an operator action applies to, and whether they may.

    Maintenance actions resolved the account from the caller's own session
    alone, so a superadmin looking at somebody else's migration could only
    ever act on their own -- live, a full ledger reset aimed at account 7
    came back "set the source domain in step 2 first" because it had
    silently resolved to the operator's own empty tenant. Same shape as the
    delta button, which built its command from op.account_id and ran against
    the wrong tenant entirely.

    Returns (account_id, error). An absent request means "my own account",
    which is what a tenant self-serving always wants.
    """
    if requested in (None, "", "null"):
        return caller_id, ""
    try:
        wanted = int(requested)
    except (TypeError, ValueError):
        return None, f"{requested!r} is not an account id"
    if wanted == caller_id:
        return wanted, ""
    # The caller may be a migration its login chose: decide as that login.
    caller = accounts_auth.get_account(caller_id) if caller_id else None
    login = (caller or {}).get("owner_id") or caller_id
    account = accounts_auth.get_account(login) if login else None
    if not accounts_auth.may_open(login, bool(account and account.get("is_superadmin")), wanted):
        return None, "that migration belongs to another account"
    return wanted, ""


def reset_drive_ledger_argv(body: dict, account_id: int | None = None) -> tuple[list[str], dict, str]:
    """
    Build the reset_drive_ledger command, or return why it must not run.

    Same typed-domain-confirms pattern as reset_target_argv, but against
    SOURCE_DOMAIN: reset_drive_ledger.py always operates on source_email
    keys (see its own --confirm-domain help text) regardless of which
    tenant's files were actually wiped, so confirming against the wrong
    domain here would silently do nothing useful even before its own guard
    catches it.
    """
    from config import Settings

    st = Settings(account_id=account_id)
    domain = (st.source_domain or "").strip().lower()
    typed = (body.get("confirm_domain") or "").strip().lower()

    if not domain:
        return [], {}, "set the source domain in step 2 first"
    if not typed:
        return [], {}, f"type the source domain ({domain}) to confirm"
    if typed != domain:
        return [], {}, f"{typed!r} does not match the source domain {domain!r}"

    argv = [PY, "reset_drive_ledger.py", "--confirm-domain", domain, "--yes"]
    services = body.get("services")
    if services:
        argv += ["--services", services if isinstance(services, str) else ",".join(services)]
    argv += _user_args(body)
    env = dict(os.environ)
    if account_id is not None:
        env.update(SOURCE_DOMAIN=st.source_domain, MIGRATION_DB=st.db_path)
    return argv, env, ""


def gcloud_env() -> dict:
    """
    Child-process environment with gcloud reachable.

    setup.sh calls `command -v gcloud`. This server is typically launched
    without an interactive shell, so it does not inherit the PATH entry the
    SDK installer added to the user's profile -- setup.sh would fail with
    "gcloud not installed" on a machine where gcloud plainly works.
    """
    env = dict(os.environ)
    try:
        from wizard import find_gcloud

        path, _how = find_gcloud()
        if path:
            env["PATH"] = os.path.dirname(path) + os.pathsep + env.get("PATH", "")
            env["GCLOUD_BIN"] = path
    except Exception:  # noqa: BLE001 - never let discovery break a run
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    return env


def seed_scopes_payload() -> dict:
    """What the seeder will and will not be able to do, by capability.

    The seeder does not authenticate once. It builds a separate credential
    per capability, each isolated to its own scopes, because a token request
    fails WHOLE if any requested scope is ungranted -- so one missing scope
    would otherwise take the entire seed down rather than the one feature.

    That isolation is also why "the seed failed with unauthorized_client"
    never said which capability was refused. This lists them, with the
    scopes each needs and whether the line this tool writes carries them.
    """
    from config import Settings

    sys.path.insert(0, os.path.join(HERE, "data-generator"))
    from seed_sandbox import (SEED_SCOPES, GROUP_WRITE_SCOPE, REPORTS_SCOPE,
                              GMAIL_PURGE_SCOPE,
                              DIRECTORY_READONLY_SCOPE)
    from provision import DIRECTORY_WRITE_SCOPE

    st = Settings()
    # The seed key's own line: the source line is the migration's alone now.
    import separate_credentials
    granted = set(separate_credentials.seed_scopes())
    caps = [
        ("Drive, Gmail, Calendar, Chat", "always", list(SEED_SCOPES)),
        ("Contacts and Tasks", "always",
         [x for x in SEED_SCOPES if "contacts" in x or "tasks" in x]),
        ("Create the test accounts", "--create-users", [DIRECTORY_WRITE_SCOPE]),
        ("Read the tenant's real headcount", "--all-users",
         [DIRECTORY_READONLY_SCOPE]),
        ("Groups, members and group-typed Drive ACLs", "--groups",
         [GROUP_WRITE_SCOPE]),
        ("Fit the seed to free licences", "--fit-to-licenses", [REPORTS_SCOPE]),
        # Without it a reset only trashes, and Gmail keeps trashed mail for
        # 30 days -- during which the migrator, which lists with
        # includeSpamTrash and preserves the TRASH label, would copy the
        # corpus the reset was meant to remove.
        ("Empty the trash on reset (not just trash it)", "--reset",
         [GMAIL_PURGE_SCOPE]),
    ]
    return {"domain": st.source_domain, "capabilities": [
        {"name": n, "flag": f, "scopes": sc,
         "granted": all(x in granted for x in sc)}
        for n, f, sc in caps]}


def dwd_payload(account_id: int | None = None) -> dict:
    """
    The exact Client ID and scope line to paste into each Admin Console.

    This is the one step no tool can perform, so the least a tool can do is
    remove every opportunity to get it wrong: the strings are produced from
    the same `config.py` functions the engine authenticates with, so they
    cannot drift from what is actually requested at runtime.
    """
    from config import Settings, TRANSFER_MODES, source_scopes, target_scopes

    def _full_union(base: "Settings", fn) -> list[str]:
        """Every scope `fn` could ever ask for, across every toggle this
        operator might flip on later -- the "one line that never needs
        re-pasting" answer, not just what today's settings happen to need.
        The Admin Console replaces the whole scope line on every edit, and
        each edit re-triggers propagation delay for the entire grant (seen
        live: ~2 min typical, up to 30), so a line that already covers a
        feature you turn on next week is strictly better than one you have
        to keep re-pasting."""
        import dataclasses

        scopes: set[str] = set()
        for mode in TRANSFER_MODES:
            for gmail in (False, True):
                for chat in (False, True):
                    for chat_mode in ("direct", "import"):
                        for contacts in (False, True):
                            for tasks in (False, True):
                                for sso in (False, True):
                                    for cal_acls in (False, True):
                                        for grp in (False, True):
                                            try:
                                                s = dataclasses.replace(
                                                    base, transfer_mode=mode,
                                                    migrate_gmail_settings=gmail,
                                                    migrate_chat=chat,
                                                    chat_space_mode=chat_mode,
                                                    migrate_contacts=contacts,
                                                    migrate_tasks=tasks,
                                                    migrate_sso=sso,
                                                    migrate_calendar_acls=cal_acls,
                                                    migrate_groups=grp,
                                                )
                                            except ValueError:
                                                # A mode this pair may not use (adaptive is
                                                # s.->t. only): it asks for nothing here. Raising
                                                # emptied the whole line for every account.
                                                continue
                                            scopes.update(fn(s))
        return sorted(scopes)

    # The signed-in account's tenants, not this process's environment.
    #
    # env.sh is sourced by systemd into the server process, and on a
    # long-lived deployment it holds whatever the first setup put there --
    # here, c.example.com and a.example.com, placeholders from August. So
    # this reported one tenant while tenant_configs held another, and the
    # Working domains card offered to wipe a domain that was not the one the
    # operator had set up. Three answers on one box: the process
    # environment, config.py's own defaults, and the account's real row.
    #
    # Settings(account_id=...) reads tenant_configs and falls back to the
    # environment only when the account has no row -- which is the right
    # order, and the one every other account-scoped path here already uses.
    st = Settings(account_id=account_id) if account_id else Settings()
    out = {"tenants": []}
    for side, key_path, scopes, admin, domain in (
        ("source", st.source_sa_key, source_scopes(st), st.source_admin, st.source_domain),
        ("target", st.target_sa_key, target_scopes(st), st.target_admin, st.target_domain),
    ):
        client_id = ""
        try:
            with open(key_path, encoding="utf-8") as fh:
                client_id = json.load(fh).get("client_id", "")
        except Exception:  # noqa: BLE001 - absent key is a normal early state
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        out["tenants"].append({
            "side": side, "domain": domain, "admin": admin,
            "client_id": client_id,
            "scopes": ",".join(scopes),
            "scope_list": scopes,
        })

    # "MIGRATE SOURCE" / "MIGRATE TARGET" -- the full union across every
    # transfer mode and optional-feature toggle, not just whichever ones are
    # on right now. This is the exact line to paste once and never revisit,
    # matched to the copy-paste blocks already worked out by hand for this
    # tenant pair; the per-tenant `scopes` field above stays as the narrower
    # "what today's settings actually need" answer.
    try:
        out["migrate_source_full"] = _full_union(st, source_scopes)
        out["migrate_target_full"] = _full_union(st, target_scopes)
    except Exception:  # noqa: BLE001 - never break /api/dwd over this extra
        out["migrate_source_full"] = []
        out["migrate_target_full"] = []

    # Provisioning a target account needs admin.directory.user (write), which
    # the migration target set deliberately does not carry. The Admin Console
    # REPLACES the scope line, so a target you intend to provision needs one
    # line carrying both -- paste the migration set alone and provisioning
    # fails with unauthorized_client, exactly as it just did.
    try:
        from config import DIRECTORY_WRITE_SCOPE
        combined = sorted(set(target_scopes(st)) | {DIRECTORY_WRITE_SCOPE})
        out["target_provision"] = {
            "scopes": ",".join(combined),
            "scope_list": combined,
        }
    except Exception:  # noqa: BLE001 - provisioning is optional; never break /api/dwd
        out["target_provision"] = {}

    # Seeding writes; migrating (on the source) reads. The Admin Console's
    # delegation editor REPLACES the scope line rather than adding to it, so a
    # source tenant you intend to seed as well as migrate needs one line
    # carrying both -- paste the migration set alone and seeding fails with
    # unauthorized_client, paste the seed set alone and the migration does.
    try:
        import provision

        data_gen = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "data-generator")
        if data_gen not in sys.path:
            sys.path.insert(0, data_gen)
        from seed_sandbox import (
            DIRECTORY_READONLY_SCOPE, REPORTS_SCOPE, SEED_SCOPES,
            _resolve_key_path,
        )

        # Every optional seed feature's scope, unioned -- --create-users,
        # --fit-to-licenses, and the default/--all-users live Directory
        # discovery all need a scope beyond the base SEED_SCOPES write set.
        # One line covering all of them means never having to work out
        # afterward which feature's unauthorized_client came from a scope
        # that simply was not asked for yet.
        full = sorted(set(SEED_SCOPES) | {
            provision.DIRECTORY_WRITE_SCOPE, REPORTS_SCOPE,
            DIRECTORY_READONLY_SCOPE,
        })
        combined = sorted(set(full) | set(source_scopes(st)))

        # Same client-id resolution seed_sandbox.py itself uses (SEED_SA_KEY,
        # falling back to the source key) -- so this names the exact Admin
        # Console entry the scopes above actually need to land on, the same
        # way the tenants loop above does for source/target.
        seed_client_id = ""
        try:
            with open(_resolve_key_path(st), encoding="utf-8") as fh:
                seed_client_id = json.load(fh).get("client_id", "")
        except Exception:  # noqa: BLE001 - absent key is a normal early state
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        # True only when no dedicated seed-sa.json exists yet and this
        # would-be seed key is actually the read-only source key -- pasting
        # the line below onto it grants it write access, which is exactly
        # the guarantee a separate SEED_SA_KEY exists to avoid.
        shares_source_key = (seed_client_id
                             and seed_client_id == out["tenants"][0]["client_id"])

        out["seed"] = {
            "client_id": seed_client_id,
            "shares_source_key": bool(shares_source_key),
            "scopes": ",".join(full),
            "scope_list": full,
            "combined": ",".join(combined),
            "combined_list": combined,
        }
    except Exception:  # noqa: BLE001 - the seeder is optional; never break /api/dwd
        out["seed"] = {}
    return _widen_to_required(out, st)


def _widen_to_required(out: dict, st) -> dict:
    """Make every paste line a superset of `required_scopes()` for its side.

    Why this exists
    ---------------
    This payload grew five independent scope lists -- one per tenant, a
    "full" line per side, a provisioning line, and the seeder's -- each
    assembled by its own union. They drifted, and the drift was invisible
    because every one of them looks complete on its own. Measured before
    this function existed:

        seed                 12 scopes, missing 4 that source requires
                             (drive.readonly, gmail.readonly,
                              calendar.readonly, admin.directory.group.readonly)
        migrate_source_full  15 scopes, missing 6 that source requires
        target_provision      7 scopes, missing 8

    A tenant set up by seeding therefore came out migrate-*incapable* by
    construction: the seed line grants what the seeder writes with, and the
    four read-only scopes it omits are exactly the ones only a migration
    reads with. That is not hypothetical -- a live source tenant granted
    from the seed line failed its migration on the missing `drive.readonly`
    with a bare `unauthorized_client` naming neither tenant nor scope.

    Widening rather than replacing is deliberate: each line's own union
    still contributes (it covers toggles `required_scopes` does not model),
    and a console grant is monotonic -- authorising a scope nobody requests
    costs nothing, while omitting one fails the entire token exchange. The
    Admin Console also replaces the whole line on every edit and re-triggers
    propagation for the whole grant, so one line that covers seeding *and*
    migration is strictly better than two that each need re-pasting.

    Enforced by tests/test_scope_guard.py, not by convention -- convention
    is what produced the drift.
    """
    import verify_scopes

    # Scopes worth GRANTING but deliberately never REQUIRED.
    #
    # The asymmetry is the point. A console grant is monotonic -- authorising
    # a scope nobody requests costs nothing -- but a scope in the code's own
    # request list that the console has not authorised fails the ENTIRE token
    # exchange, so every migration on every tenant that had not re-pasted
    # would break. These therefore ride along on the paste line, and the
    # features behind them degrade to "not available" until it is pasted.
    optional = verify_scopes.OPTIONAL_SCOPES

    def _widen(entry: dict, side: str) -> None:
        try:
            need = set(verify_scopes.required_scopes(st, side)) | optional
        except Exception:      # noqa: BLE001 - never break /api/dwd
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            return
        have = set(entry.get("scope_list") or [])
        if not have:
            have = {x.strip() for x in (entry.get("scopes") or "").split(",")
                    if x.strip()}
        merged = sorted(have | need)
        entry["scopes"] = ",".join(merged)
        entry["scope_list"] = merged
        if "combined_list" in entry or "combined" in entry:
            combined = sorted(set(entry.get("combined_list") or []) | set(merged))
            entry["combined"] = ",".join(combined)
            entry["combined_list"] = combined

    for t in out.get("tenants", []):
        _widen(t, t.get("side") or t.get("tenant") or "source")
    for key, side in (("migrate_source_full", "source"),
                      ("migrate_target_full", "target"),
                      ("target_provision", "target"),
                      # The seeder writes into the source tenant, and shares
                      # that tenant's console entry unless a dedicated
                      # SEED_SA_KEY exists -- so it is the source side that
                      # has to end up complete.
                      ("seed", "source")):
        entry = out.get(key)
        if isinstance(entry, dict) and entry:
            _widen(entry, side)
        elif isinstance(entry, list) and entry:
            wrapper = {"scope_list": entry}
            _widen(wrapper, side)
            out[key] = wrapper["scope_list"]
        elif isinstance(entry, str) and entry:
            wrapper = {"scopes": entry}
            _widen(wrapper, side)
            out[key] = wrapper["scopes"]
    return out


def scope_diagnosis(tenant: str) -> dict:
    """
    Which scope, exactly, is not authorised -- for a tenant whose combined
    request fails.

    A single unauthorised (or not-yet-propagated) scope fails the *entire*
    combined token request with the same generic unauthorized_client error,
    whatever else in that request is fine. Diagnosing which one requires
    minting a separate token per scope and checking each in isolation --
    this was done live, more than once, over SSH by hand before this
    existed. This is that same bisection, as a button instead of a manual
    session.

    Deliberately explicit-trigger only (POST /api/scope_diagnosis), never
    on a poll path: bisecting N scopes is N+1 live token mints against
    Google, the same "no live API call on a poll loop" rule
    webui_spa.py's module docstring states for exactly this reason.
    """
    from config import Settings, source_scopes, target_scopes

    st = Settings()
    if tenant == "source":
        key, admin = st.source_sa_key, st.source_admin
        scopes, domain = source_scopes(st), st.source_domain
    elif tenant == "target":
        key, admin = st.target_sa_key, st.target_admin
        scopes, domain = target_scopes(st), st.target_domain
    else:
        return {"tenant": tenant, "error": "tenant must be 'source' or 'target'"}

    result: dict = {"tenant": tenant, "domain": domain, "admin": admin,
                    "combined_ok": False, "error": "", "scopes": []}
    if not admin:
        result["error"] = f"no admin configured for {tenant} (set it in step 2)"
        return result
    if not (key and os.path.isfile(key)):
        result["error"] = f"no key file for {tenant} yet"
        return result

    def _try(scope_list: list[str]) -> tuple[bool, str]:
        try:
            from google.auth.transport.requests import Request
            from google.oauth2 import service_account

            creds = service_account.Credentials.from_service_account_file(
                key, scopes=scope_list).with_subject(admin)
            creds.refresh(Request())
            return True, ""
        except Exception as exc:  # noqa: BLE001 - reporting the failure is the point
            return False, str(exc)[:200]

    ok, err = _try(scopes)
    result["combined_ok"] = ok
    if ok:
        result["scopes"] = [{"scope": s, "ok": True} for s in scopes]
        return result

    # Only bisect on failure -- a passing combined check already answers
    # the question for every scope in it, at 1/N the cost.
    result["error"] = err
    for s in scopes:
        s_ok, s_err = _try([s])
        result["scopes"].append({"scope": s, "ok": s_ok, "error": "" if s_ok else s_err})
    return result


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


def _compute_status(account_id: int | None = None) -> dict:
    if State is None or build_steps is None:
        return {"error": "wizard.py could not be imported; run from the repo root"}
    return _status_uncached(account_id)


def _refresh_snapshot(key=None, account_id: int | None = None) -> None:
    try:
        data = _compute_status(account_id)
        with _snap_lock:
            _snaps[key] = {"data": data, "at": time.time()}
    finally:
        with _snap_lock:
            _snap_busy.discard(key)


def check_step(n: int) -> dict:
    """
    Re-evaluate one step, now, and say whether it is satisfied.

    Deliberately synchronous and uncached: this is the operator asking "did
    what I just did work?", and the answer has to reflect the last thirty
    seconds, not a snapshot taken before they went to the Admin Console.
    """
    _invalidate_all()
    try:
        data = _compute_status()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"could not evaluate: {exc}"}
    if data.get("error"):
        return {"ok": False, "error": data["error"]}

    step = next((s for s in data["steps"] if s["n"] == n), None)
    if not step:
        return {"ok": False, "error": f"no step {n}"}

    state = step["state"]
    satisfied = state in ("done", "skip")
    return {
        "ok": satisfied,
        "state": state,
        "title": step["title"],
        "detail": step.get("note") or "",
        "msg": ("satisfied" if state == "done" else
                "not needed for this run" if state == "skip" else
                "still outstanding"),
    }


def _invalidate_all() -> None:
    """Both caches. A button press that only clears one leaves half the
    dashboard reporting the world as it was before the press."""
    invalidate_status()
    invalidate_spa_cache()


def invalidate_status() -> None:
    """
    Drop the cached snapshot so the next poll recomputes.

    Anything that changes what the steps *mean* has to call this. Without it a
    configuration change is invisible for up to STATUS_TTL seconds -- switching
    run mode appeared to do nothing at all, because the answer had already been
    computed under the old setting and was simply replayed.
    """
    # Every tenant's entry, not just the caller's: what changed is env.sh
    # or the run mode, which is a property of the box.
    with _snap_lock:
        for entry in _snaps.values():
            entry["at"] = 0.0


def status_payload(account_id: int | None = None) -> dict:
    """The cached snapshot for one account. Never blocks on a preflight."""
    key = account_id
    with _snap_lock:
        entry = _snaps.get(key)
        data = entry["data"] if entry else None
        age = time.time() - entry["at"] if entry else 0.0

    if data is None:
        # First call for this account: nothing to show yet, so pay for it
        # once rather than answering with another tenant's numbers.
        with _snap_lock:
            _snap_busy.add(key)
        _refresh_snapshot(key, account_id)
        with _snap_lock:
            return dict(_snaps[key]["data"], stale=False)

    with _snap_lock:
        refresh = age > STATUS_TTL and key not in _snap_busy
        if refresh:
            _snap_busy.add(key)
    if refresh:
        threading.Thread(target=_refresh_snapshot, args=(key, account_id),
                         daemon=True).start()

    return dict(data, stale=age > STATUS_TTL, age=round(age, 1))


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


def _stamp(account_id: int | None) -> tuple:
    """Everything a stable payload reads, without reading it: the ledger's files, the job's
    start and end, and the day (gb_today starts again at midnight UTC)."""
    return (cpdb.ledger_stamp(account_context.db_path(account_id)), JOB.started, JOB.finished,
            time.strftime("%Y-%m-%d", time.gmtime()))


def _cached_payload(name: str, fn, account_id: int | None, stable: bool = False):
    """fn(account_id), memoised per (reader, account) for SPA_TTL seconds.

    The first call for a key pays for itself -- there is nothing to show yet
    and a wrong answer is worse than a slow one. Every later call is served
    from the entry while a single background thread refreshes it, so N
    pollers cost the same as one. stable: fn reads nothing _stamp does not
    cover, so while the stamp is unchanged the entry stands (SPA_MAX_STALE).
    """
    key = (name, account_id)
    now = time.time()
    with _spa_lock:
        entry = _spa_cache.get(key)

    if entry is None:
        stamp = _stamp(account_id) if stable else None   # before the read: a write during it shows next time
        t0 = time.monotonic()
        data = fn(account_id)
        with _spa_lock:
            _spa_cache[key] = {"data": data, "at": time.time(), "built": time.time(),
                               "cost": time.monotonic() - t0, "stamp": stamp}
        return data

    if now - entry["at"] > max(SPA_TTL, entry.get("cost", 0.0) * SPA_COST_MULTIPLE):
        if (stable and now - entry.get("built", 0.0) < SPA_MAX_STALE
                and entry.get("stamp") == _stamp(account_id)):
            with _spa_lock:
                entry["at"] = now          # nothing it reads has changed: it still stands
            return entry["data"]
        with _spa_lock:
            start = key not in _spa_busy
            if start:
                _spa_busy.add(key)

        def _refresh() -> None:
            try:
                stamp = _stamp(account_id) if stable else None
                t0 = time.monotonic()
                data = fn(account_id)
                with _spa_lock:
                    _spa_cache[key] = {"data": data, "at": time.time(), "built": time.time(),
                                       "cost": time.monotonic() - t0, "stamp": stamp}
            except Exception as exc:      # noqa: BLE001
                # Keep serving the stale entry: a failed refresh is not a
                # reason to blank a dashboard that was working a moment ago.
                log.warning("could not refresh %s for account %s: %r",
                            name, account_id, exc)
            finally:
                with _spa_lock:
                    _spa_busy.discard(key)

        if start:
            threading.Thread(target=_refresh, daemon=True).start()

    return entry["data"]


def invalidate_spa_cache() -> None:
    """Drop it, so the next poll recomputes. Anything that changes what
    these describe -- a launch, a stop, a reset -- should call this, or the
    UI looks frozen for up to SPA_TTL after a button press."""
    with _spa_lock:
        _spa_cache.clear()


def _RUN_MODES() -> dict:
    from wizard import RUN_MODES

    return {k: {"label": v["label"], "blurb": v["blurb"],
                "setup": v.get("setup", []),
                "requires": v.get("requires", []),
                "runs": v.get("runs", [])}
            for k, v in RUN_MODES.items()}


def _status_uncached(account_id: int | None = None) -> dict:
    st = State(account_id=account_id)
    steps = build_steps(st)
    ok, failed, users_done = st.migration_progress()
    return {
        "env": {k: st.env.get(k, "") for k in
                ("SOURCE_DOMAIN", "TARGET_DOMAIN", "AUTH_MODE", "TRANSFER_MODE")},
        "steps": [{"n": s["n"], "title": s["title"], "state": s["state"],
                   "note": s.get("note", ""),
                   # The wizard UI shows one step at a time, so it needs the
                   # explanatory text too -- not just the status line.
                   "help": s.get("help", []),
                   "auto": s.get("auto", ""),
                   "manual": bool(s.get("manual")),
                   "skipped": bool(s.get("skipped")),
                   "actions": [a for a in STEP_ACTIONS.get(s["n"], []) if a in ACTIONS]}
                  for s in steps],
        # Skipped steps are neither done nor outstanding, so counting them in
        # the total would leave every run stuck below 100%.
        "done": sum(1 for s in steps if s["state"] == "done"),
        "total": sum(1 for s in steps if s["state"] != "skip"),
        "migrated": ok, "failed": failed,
        "users_done": users_done, "users_total": st.identities_loaded(),
    }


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


def _services_in_ledger(account_id: int | None) -> set:
    """Which optional services this migration actually moved something for.

    A verification pass must check what was DONE, not what the toggles
    happen to say now. Live: a reconcile over a run that had migrated 4,975
    contacts and 3,980 tasks reported

        note: contacts requested but MIGRATE_CONTACTS is off -- skipping.
        note: tasks requested but MIGRATE_TASKS is off -- skipping.

    and went on to compare three services out of six. The toggles default
    those off, and they had never been turned on in this process -- so the
    fidelity check silently covered half the migration while presenting
    itself as the fidelity check.
    """
    conn = _db_conn(account_id)
    if conn is None:
        return set()
    found = set()
    try:
        for svc, types in _SERVICE_ITEMS.items():
            marks = ",".join("?" * len(types))
            row = conn.execute(
                f"SELECT 1 FROM audit_log WHERE item_type IN ({marks}) "
                "AND status='SUCCESS' LIMIT 1", types).fetchone()
            if row:
                found.add(svc)
    except Exception as exc:      # noqa: BLE001 - never block an action
        log.warning("could not read services from the ledger: %r", exc)
    finally:
        conn.close()
    return found


def _service_env(account_id: int | None = None,
                 from_ledger: bool = False) -> dict:
    """gcloud_env(), plus the per-user service toggles made explicit.

    from_ledger unions in whatever the ledger proves was migrated, so a
    verification pass covers the run it is verifying rather than the
    checkboxes someone last touched.
    """
    env = gcloud_env()
    on = {k for k, v in _RUN_STATE["services"].items() if v}
    if from_ledger:
        on |= _services_in_ledger(account_id)
    for key, flag in (("chat", "MIGRATE_CHAT"), ("contacts", "MIGRATE_CONTACTS"),
                      ("tasks", "MIGRATE_TASKS")):
        env[flag] = "true" if key in on else "false"
    return env


def _db_conn(account_id: int | None = None):
    """A read-only connection to one account's resume ledger, or None.

    Every SPA payload below opens the ledger through here, so an account
    threaded to this call scopes all of them at once. None keeps the
    operator's env.sh ledger, which is what the SSH-tunnel path reads.
    """
    import sqlite3

    from config import Settings

    path = Settings(account_id=account_id).db_path
    if not os.path.exists(path):
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _serialize_snapshot(snap) -> dict:
    return {
        "users": [{
            "source": u.source, "target": u.target, "status": u.status,
            "drive_done": u.drive_done, "drive_failed": u.drive_failed,
            "drive_skipped": u.drive_skipped,
            "mail_done": u.mail_done, "mail_failed": u.mail_failed,
            "mail_skipped": u.mail_skipped,
            "cal_done": u.cal_done, "cal_failed": u.cal_failed,
            "acl_failed": u.acl_failed, "bytes_moved": u.bytes_moved,
            "exp_drive": u.exp_drive, "exp_mail": u.exp_mail,
            "gb_today": u.gb_today,
            "done": u.done, "failed": u.failed,
            "expected": u.expected, "fraction": u.fraction,
        } for u in snap.users],
        "failures": snap.failures,
        "totals": snap.totals,
        "collected_at": snap.collected_at,
        "error": snap.error,
    }


def snapshot_payload(account_id: int | None = None) -> dict:
    """The TUI snapshot plus the launch toggles, for the page's poll loop."""
    import sqlite3

    import tui
    from config import Settings

    conn = _db_conn(account_id)
    if conn is None:
        return {"error": "no database yet — run init-db or create identities.csv",
                "toggles": dict(_RUN_STATE), "snapshot": None}
    try:
        snap = tui.collect_snapshot(conn, Settings(account_id=account_id).effective_upload_cap())
    except sqlite3.Error as exc:
        return {"error": f"db read error: {exc}",
                "toggles": dict(_RUN_STATE), "snapshot": None}
    finally:
        conn.close()
    return {"error": "", "toggles": dict(_RUN_STATE),
            "snapshot": _serialize_snapshot(snap)}


def identities_payload(account_id: int | None = None) -> dict:
    """Every identity_map row, for the Identities page.

    The legacy dashboard's own identities tab called this route and
    /api/identities/save below, but neither ever existed server-side --
    both 404'd. Built for real here rather than porting that dead behavior.
    """
    import sqlite3

    conn = _db_conn(account_id)
    if conn is None:
        return {"error": "no database yet — run init-db or create identities.csv",
                "rows": []}
    try:
        rows = conn.execute(
            "SELECT source_email, target_email, entity_type, status "
            "FROM identity_map ORDER BY source_email").fetchall()
    except sqlite3.Error as exc:
        return {"error": f"db read error: {exc}", "rows": []}
    finally:
        conn.close()
    out = [dict(r) for r in rows]
    # Several sources sharing one target is consolidation -- leavers into an
    # archive, duplicate accounts merged. The schema has always allowed it
    # (source_email is the key, target_email is not unique) and the engine
    # nests each source's tree under a folder named for them, but nothing
    # ever showed that it was happening, so a typo in a target address and a
    # deliberate merge looked identical.
    counts: dict[str, int] = {}
    for r in out:
        t = (r.get("target_email") or "").lower()
        counts[t] = counts.get(t, 0) + 1
    for r in out:
        r["mergedInto"] = counts.get((r.get("target_email") or "").lower(), 0) > 1
    return {"error": "", "rows": out,
            "merges": {t: n for t, n in counts.items() if n > 1}}


def next_actions_payload(account_id: int | None = None) -> dict:
    """What to do now, from the ledger. Read-only.

    Its own error channel: a panel that answers "what should I do?" with
    silence reads as "nothing", which is the one answer it must never give
    by accident.
    """
    from config import Settings as _S
    import next_actions

    try:
        st = _S(account_id=account_id) if account_id else _S()
        conn = _db_conn(account_id)
        if conn is None:
            return {"error": "no ledger yet -- run init-db", "items": []}
        conn.close()
        from db import MigrationDB
        return {"error": "", "items": next_actions.assess(MigrationDB(st.db_path), st)}
    except Exception as exc:      # noqa: BLE001
        return {"error": str(exc)[:200], "items": []}


def licences_payload(side: str = "target",
                     account_id: int | None = None) -> dict:
    """Who holds which licence, and what this tenant has to give.

    An unlicensed target account accepts almost nothing, and the migration
    then fails per user with errors that never say "licensing" -- so the
    answer belongs on screen next to the identity map, before a run, rather
    than in the failures afterwards.

    `assignable` is what the tenant is actually using: SKUs are listed from
    the live assignments rather than from the full catalogue, because
    offering an operator a SKU this customer has no seats for produces a
    confident 412 at the worst moment.
    """
    from config import Settings as _S
    import tenant_inventory

    st = _S(account_id=account_id) if account_id else _S()
    by_email, err = tenant_inventory.licenses(st, side)
    seen: dict[str, int] = {}
    for sku in by_email.values():
        seen[sku] = seen.get(sku, 0) + 1
    return {
        "side": side,
        "error": err,
        "byEmail": by_email,
        "assignable": [
            {"skuId": sku, "name": tenant_inventory.SKU_NAMES.get(sku, sku),
             "inUse": n}
            for sku, n in sorted(seen.items(), key=lambda kv: -kv[1])
        ],
        "unlicensed": sorted(e for e, v in by_email.items() if not v),
    }


def storage_summary_payload(account_id: int | None = None) -> dict:
    """What "full" would even mean for this tenant, before anyone fills it.

    Built for the Top Up panel's "fill until full" control: an operator
    picking a percentage deserves to see what it is a percentage OF. Per
    licence SKU, not per account -- a domain with a mixed licence roster
    has one real storage ceiling per SKU, and querying all 300 accounts to
    say the same three numbers three hundred times would be the one call
    per user this function's own sibling (licences_payload) specifically
    avoids.

    SOURCE only: seeding, and therefore topping up, only ever touches the
    source tenant -- see SeedTopUp.tsx's own comment on why.
    """
    from config import Settings as _S
    import tenant_inventory
    from auth import AuthManager

    st = _S(account_id=account_id) if account_id else _S()
    by_email, err = tenant_inventory.licenses(st, "source")
    if err == "tenant not configured":
        err = ("this account has no SOURCE tenant set up (only a target), "
               "so there is nothing here to seed or fill -- top-up only "
               "ever writes to the source side")
    if err:
        return {"error": err, "skus": []}

    # One representative email per SKU -- first occurrence, stable ordering
    # so the same SKU does not silently point at a different sample user
    # between two calls.
    first_email: dict[str, str] = {}
    for email, sku in by_email.items():
        if sku and sku not in first_email:
            first_email[sku] = email

    try:
        auth = AuthManager(st)
    except Exception as exc:      # noqa: BLE001
        return {"error": str(exc)[:200], "skus": []}

    skus = []
    total = sum(1 for v in by_email.values() if v)
    for sku, email in first_email.items():
        # limitBytes is ONE ACCOUNT'S share, from its licence. poolBytes is
        # what Drive itself reports as the limit, which for a pooled tenant is
        # the whole tenant's storage and the same number for every user --
        # 300 Business Starter accounts report 9,000 GB, not 30. Filling to a
        # percentage of THAT sent every account after the entire pool.
        entry = {"skuId": sku, "name": tenant_inventory.SKU_NAMES.get(sku, sku),
                 "accounts": sum(1 for v in by_email.values() if v == sku),
                 "sampleUser": email, "limitBytes":
                 tenant_inventory.SKU_STORAGE_BYTES.get(sku),
                 "poolBytes": None, "error": ""}
        try:
            drive = auth.source_drive(email)
            about = drive.about().get(fields="storageQuota").execute()
            limit = (about.get("storageQuota") or {}).get("limit")
            # Absent, not 0: an unlimited-storage plan reports no limit at
            # all, which is a different fact from "zero bytes allowed" and
            # must not render as either.
            entry["poolBytes"] = int(limit) if limit else None
            # A licence not in the table is not guessed at -- except the one
            # case that is exact: the only licence in the tenant, so the pool
            # divided by every account is that licence's share.
            if entry["limitBytes"] is None and entry["poolBytes"] \
                    and len(first_email) == 1 and total:
                entry["limitBytes"] = entry["poolBytes"] // total
        except Exception as exc:      # noqa: BLE001 - one SKU's failure
            # must not blank the panel for every other SKU in the mix.
            entry["error"] = str(exc)[:160]
        skus.append(entry)
    return {"error": "", "skus": skus}


def licence_preflight(account_id: int | None = None) -> dict:
    """Will the target run out of licences before the migration finishes?

    Asked BEFORE a run, because afterwards it is unrecognisable. An
    unlicensed account has no Drive and no Gmail, and Google says so with
    401 "Active session is invalid. Error code: 4" and 400 "Mail service
    not enabled" -- neither of which contains the word licence. Live, a
    tenant holding 201 accounts against 200 seats produced exactly that,
    twice, and was read as an outage both times.

    The comparison is per PAIR, not per tenant: what matters is whether the
    specific target address a source user is mapped to holds a licence, not
    whether the tenant has seats somewhere. Seats-in-total is not readable
    at all without the Reseller API, which a directly-managed customer does
    not have -- so this counts what IS knowable and never guesses at the
    rest.
    """
    import tenant_inventory
    from config import Settings as _S

    st = _S(account_id=account_id) if account_id else _S()
    src_by_email, src_err = tenant_inventory.licenses(st, "source")
    tgt_by_email, tgt_err = tenant_inventory.licenses(st, "target")

    pairs: list[tuple[str, str]] = []
    try:
        from db import MigrationDB
        # Plain read, no `with`: sqlite3's connection context manager opens a
        # transaction, and this must not take a write lock on a ledger a
        # migration may be running against.
        pairs = [(r["source_email"], r["target_email"])
                 for r in MigrationDB(st.db_path).conn.execute(
                     "SELECT source_email, target_email FROM identity_map "
                     "WHERE entity_type='user'")]
    except Exception as exc:      # noqa: BLE001 - advisory, never blocking
        return {"error": f"could not read the identity map: {str(exc)[:160]}",
                "pairs": 0}

    # Lower-cased on both sides: the Licensing API answers with whatever
    # case the account was created in, the ledger with whatever was typed.
    tgt_licensed = {e.lower() for e, sku in tgt_by_email.items() if sku}
    src_licensed = {e.lower() for e, sku in src_by_email.items() if sku}

    unlicensed_targets = sorted(
        {t for _, t in pairs if t and t.lower() not in tgt_licensed})
    # Several source users already pointed at one target: the merge is not a
    # hypothetical remedy, it is a thing this ledger may already be doing.
    per_target: dict[str, int] = {}
    for _, t in pairs:
        per_target[t.lower()] = per_target.get(t.lower(), 0) + 1
    merged = {t: n for t, n in per_target.items() if n > 1}

    return {
        "pairs": len(pairs),
        "sourceLicensed": len(src_licensed),
        "targetLicensed": len(tgt_licensed),
        # The number that decides the warning: pairs whose TARGET cannot
        # receive anything today.
        "shortfall": len(unlicensed_targets),
        "unlicensedTargets": unlicensed_targets[:200],
        "mergedTargets": [{"target": t, "sources": n}
                          for t, n in sorted(merged.items(), key=lambda kv: -kv[1])[:50]],
        "sourceDomain": st.source_domain, "targetDomain": st.target_domain,
        # Reported, not raised: this needs a scope most tenants have never
        # granted, and a panel that cannot read licences must say so rather
        # than render a confident zero.
        "sourceError": src_err, "targetError": tgt_err,
    }


def save_identity_pair(source_email: str, target_email: str) -> dict:
    """Append one hand-entered source->target pair to identities.csv.

    Additive only: identities.csv is what init_db/init_db_auto read from
    (see ACTIONS above), so a pair added here takes effect the next time
    either of those actions runs -- this never writes to identity_map
    directly, keeping "what init-db will load" and "what is already
    loaded" the same one honest source of truth.
    """
    import csv

    source_email = source_email.strip().lower()
    target_email = target_email.strip().lower()
    if not source_email or "@" not in source_email:
        return {"ok": False, "error": "source_email must be a real address"}
    if not target_email or "@" not in target_email:
        return {"ok": False, "error": "target_email must be a real address"}

    path = IDENTITIES_CSV_PATH
    existing = read_identity_csv_domains_safe(path)
    if any(r["source_email"].lower() == source_email for r in existing):
        return {"ok": False, "error": f"{source_email} is already in identities.csv"}

    is_new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        if is_new:
            writer.writerow(["source_email", "target_email"])
        writer.writerow([source_email, target_email])
    return {"ok": True, "total": len(existing) + 1}


def read_identity_csv_domains_safe(path: str) -> list[dict]:
    """Same shape as main.py's read_identity_csv_domains, without importing
    main.py itself (a large CLI module) just for this one helper)."""
    import csv

    out = []
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                out.append({"source_email": (row.get("source_email") or "").strip(),
                           "target_email": (row.get("target_email") or "").strip()})
    except (OSError, csv.Error):
        return []
    return out


def spa_users_payload(account_id: int | None = None) -> dict:
    """User[] for migration-webui, read-only from the ledger. See webui_spa.py."""
    import sqlite3

    import webui_spa
    from config import Settings

    conn = _db_conn(account_id)
    if conn is None:
        return {"error": "no database yet — run init-db or create identities.csv",
               "users": []}
    try:
        return {"error": "", "users": webui_spa.users_payload(
            conn, Settings(account_id=account_id).effective_upload_cap())}
    except sqlite3.Error as exc:
        return {"error": f"db read error: {exc}", "users": []}
    finally:
        conn.close()


def _ledger_progress_fraction(account_id: int | None = None,
                              users: list[str] | None = None) -> float | None:
    """Cached: /api/job and /api/spa/activity (left uncached as a "64 ms"
    reader) both reach this on every poll, and tui.collect_snapshot is a
    full-ledger scan. Live, 1.73M audit_log rows: py-spy caught three request
    threads inside it at once while one tab held webui.py at ~80% of a core."""
    if users:
        return _cached_payload("ledger_progress_fraction:" + ",".join(sorted(users)),
                               lambda a: _ledger_progress_fraction_uncached(a, users),
                               account_id, stable=True)
    return _cached_payload("ledger_progress_fraction",
                           _ledger_progress_fraction_uncached, account_id, stable=True)


def _users_progress_fraction(snap, users: list[str]) -> float | None:
    """How far a run for these users is through their Drive and mail: items
    REACHED (copied, failed or skipped -- a Split run leaves most mail to the DMS,
    and copied-only would never reach 100%) over what discovery expected, each
    service capped at its own expectation. None when nothing was discovered."""
    want = {u.lower() for u in users}
    reached = expected = 0
    for u in snap.users:
        if u.source.lower() not in want:
            continue
        reached += min(u.drive_done + u.drive_failed + u.drive_skipped, u.exp_drive)
        reached += min(u.mail_done + u.mail_failed + u.mail_skipped, u.exp_mail)
        expected += u.exp_drive + u.exp_mail
    return reached / expected if expected > 0 else None


def _ledger_progress_fraction_uncached(account_id: int | None = None,
                                      users: list[str] | None = None) -> float | None:
    """The same items_done/items_expected fraction the header progress bar
    and snapshot_payload() already compute from the ledger -- reused here
    rather than re-derived, since tui.collect_snapshot() is the one place
    that already resolves partial per-service completion into one number."""
    import sqlite3

    from config import Settings

    conn = _db_conn(account_id)
    if conn is None:
        return None
    try:
        import tui

        snap = tui.collect_snapshot(conn, Settings(account_id=account_id).effective_upload_cap())
        if users:
            return _users_progress_fraction(snap, users)
        return snap.totals.get("fraction")
    except sqlite3.Error:
        return None
    finally:
        conn.close()


_LEDGER_SEEN: dict = {}


def _ledger_eta(key, frac: float, elapsed: float, now=None) -> int | None:
    """Seconds left for a ledger-backed run, from progress made SINCE it was first
    seen -- never from elapsed time alone. The ledger fraction includes everything
    earlier runs did, so a resumed run read "55%, ~20s left" 25 seconds in. None
    until this run has moved the fraction at all."""
    t = (now or time.time)()
    start = t - elapsed
    seen = _LEDGER_SEEN.get(key)
    if seen is None or abs(seen[0] - start) > 60:       # first look, or a new run
        _LEDGER_SEEN[key] = (start, t, frac)
        return None
    _, t0, f0 = seen
    if frac <= f0 or t <= t0:
        return None
    return round((1 - frac) * (t - t0) / (frac - f0))


def _job_progress(name: str, lines: list[str], elapsed: float,
                  account_id: int | None = None,
                  users: list[str] | None = None) -> tuple[int | None, int | None]:
    """(progressPct, etaSeconds) for the running job, or (None, None) when
    there is no reliable source for either -- guessing a percentage from
    nothing but log lines is worse than showing none at all.

    ETA is extrapolated linearly from elapsed time and fraction complete:
    it assumes the remaining work costs the same, per item, as the work
    already done. That is wrong the instant one user has 10x another's
    mailbox, but it is the same assumption every "time remaining" bar
    anyone has ever used makes, and it gets more accurate as fraction
    grows -- which is exactly when an operator starts actually watching it.

    account_id matters only for the ledger-backed branch below: a migrate
    for account 3 has account 3's own migration.db, and reading the legacy
    (account_id=None) one instead -- which every caller here did until this
    parameter existed -- finds a different tenant's ledger, or none at all,
    and reports no progress for a run that is plainly making some. Confirmed
    live: Progress and ETA read "--" for a real, healthy multi-hour SaaS
    migration the whole time it ran, because nothing had ever threaded the
    account through to here.
    """
    # A job that counts itself wins over every heuristic below: it is the
    # job's own statement of where it is, not an inference about it -- but
    # only about the phase it is in now, not one it finished an hour ago.
    lines = _current_phase(lines)
    if name in ("migrate", "delta"):
        lines = [ln for ln in lines if not _NOT_JOB_PROGRESS_RE.match(ln)]
    # A migration's own counters are its sub-steps' (groups "[2/2]", shared drives "[1/1]"),
    # never the run: live, dharan.gov.np read 100% minutes into a pass. Its progress is the
    # ledger's done over discovery's expected, below.
    pct = None if name in ("migrate", "delta") else _counter_progress_pct(lines)
    if name == "verify" and pct is not None and pct >= 100:
        return None, None  # Counted phase complete; live job may still reconcile or recheck.
    if pct is not None:
        pass
    elif name == "seed":
        pct = _seed_job_pct(lines)
        if pct is None:
            pct = _seed_progress_pct(lines)
    elif name in ("migrate", "delta", "discover"):
        frac = (_ledger_progress_fraction(account_id, users) if users
                else _ledger_progress_fraction(account_id))
        pct = round(frac * 100) if frac is not None else None
        if frac is not None:
            return pct, _ledger_eta((account_id, tuple(users or ())), frac, elapsed)
    # A live process can still be doing cleanup after its counted work hits
    # 100%, but there is no meaningful time-left projection at that point.
    # Returning zero produced the contradictory "100% · ETA 0s" pill while
    # the job was still running (and, for stale counters, still had work).
    if pct is None or pct <= 0 or pct >= 100 or elapsed <= 0:
        return pct, None
    eta = round(elapsed * (100 - pct) / pct)
    return pct, eta


def _job_activity_entry() -> dict | None:
    """
    A synthetic ActivityEvent for the one background job, if any.

    audit_log-backed activity is structurally blind to seed_sandbox.py,
    reset_target.py, and deploy_remote.py: none of them ever write a row
    to it (seed_sandbox.py calls Google's APIs directly; see
    webui_spa.py's module docstring on why nothing here makes a live API
    call of its own). Without this, "what is happening right now" lived in
    two places depending on which kind of work it was -- the ledger-backed
    feed for a migration, and only JobProgress's own panel for everything
    else -- and a seed run looked like nothing was happening at all here.

    Reshapes the same live Job state JobProgress already streams (see
    Job.snapshot()) into one row at the front of the list, so it is not a
    second thing to check.
    """
    snap = JOB.snapshot()
    if not snap["running"]:
        ext = _external_job_snapshot()
        if ext is not None:
            snap = ext
    if not snap["name"]:
        return None
    last = next((ln for ln in reversed(snap["lines"]) if ln.strip()), "")
    if snap["running"]:
        status, action = "in_progress", f"{snap['name']} running"
    elif snap["rc"] == 0:
        status, action = "completed", f"{snap['name']} finished"
    else:
        status, action = "needs_attention", f"{snap['name']} stopped (exit {snap['rc']})"
    return {
        "id": f"job:{snap['name']}:{snap['total']}",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "user": "System",
        "action": action,
        "status": status,
        "details": last[:200] or None,
        # See Job.snapshot()/_job_progress(): percentage can still be
        # meaningful after a job stops (its final figure), an ETA cannot.
        "progressPct": snap["progressPct"],
        "etaSeconds": snap["etaSeconds"],
    }


def spa_activity_payload(account_id: int | None = None) -> dict:
    import sqlite3

    import webui_spa

    job_entry = _job_activity_entry()
    conn = _db_conn(account_id)
    if conn is None:
        # Still surfaced: a job can run before init-db has ever been done
        # (a seed-only session, say), and the operator should see it -- but
        # the "no database yet" note is real diagnostic information too
        # (see ActivityFeed.tsx's error banner), so it is kept, not dropped
        # just because there also happens to be a job to show.
        return {"error": "no database yet", "activity": [job_entry] if job_entry else []}
    try:
        activity = webui_spa.activity_payload(conn)
        return {"error": "", "activity": ([job_entry] if job_entry else []) + activity}
    except sqlite3.Error as exc:
        return {"error": f"db read error: {exc}",
               "activity": [job_entry] if job_entry else []}
    finally:
        conn.close()


def spa_metrics_payload(account_id: int | None = None) -> dict:
    import sqlite3

    import tui
    import webui_spa
    from config import Settings

    settings = Settings(account_id=account_id)

    def ledger_totals(account_id):
        conn = _db_conn(account_id)
        if conn is None:
            return {}
        try:
            return tui.collect_snapshot(conn, settings.effective_upload_cap()).totals
        except sqlite3.Error:
            return {}
        finally:
            conn.close()

    # The host figures (load, RAM, disk) stay live; only the ledger scan behind them is
    # kept while the ledger stands.
    totals = _cached_payload("spa_metrics_totals", ledger_totals, account_id, stable=True)
    return webui_spa.metrics_payload(settings, settings.effective_upload_cap(), totals)


def spa_stages_payload(account_id: int | None = None) -> dict:
    import sqlite3

    import webui_spa
    from config import Settings

    conn = _db_conn(account_id)
    if conn is None:
        return {"error": "no database yet", "stages": []}
    try:
        return {"error": "", "stages": webui_spa.stages_payload(
            conn, Settings(account_id=account_id), JOB.finished)}
    except sqlite3.Error as exc:
        return {"error": f"db read error: {exc}", "stages": []}
    finally:
        conn.close()


def spa_shared_drives_payload(account_id: int | None = None) -> dict:
    import sqlite3

    import webui_spa

    conn = _db_conn(account_id)
    if conn is None:
        return {"error": "no database yet", "sharedDrives": {}}
    try:
        return {"error": "", "sharedDrives": webui_spa.shared_drives_payload(conn)}
    except sqlite3.Error as exc:
        return {"error": str(exc), "sharedDrives": {}}


def spa_verification_payload(account_id: int | None = None) -> dict:
    import sqlite3

    import webui_spa
    from config import Settings

    conn = _db_conn(account_id)
    if conn is None:
        return {"error": "no database yet", "verification": []}
    try:
        return {"error": "", "verification": webui_spa.verification_payload(
            conn, Settings(account_id=account_id))}
    except sqlite3.Error as exc:
        return {"error": f"db read error: {exc}", "verification": []}
    finally:
        conn.close()


def spa_report_payload(account_id: int | None = None) -> dict:
    import sqlite3

    import webui_spa
    from config import Settings

    conn = _db_conn(account_id)
    if conn is None:
        return {"error": "no database yet", "report": None}
    try:
        # The most recently run job's own timing, not a scan over audit_log --
        # see webui_spa.report_payload's docstring for why.
        report = webui_spa.report_payload(conn, Settings(account_id=account_id), JOB.started, JOB.finished)
        return {"error": "", "report": report}
    except sqlite3.Error as exc:
        return {"error": f"db read error: {exc}", "report": None}
    finally:
        conn.close()


def scope_payload(account_id: int | None = None) -> dict:
    """The scope matrix plus discovered volume, rendered server-side."""
    import scope as scope_mod

    conn = _db_conn(account_id)
    volume = {}
    if conn is not None:
        try:

            class _Shim:
                conn = conn

            volume = scope_mod.planned_volume(_Shim())
        except Exception:  # noqa: BLE001
            volume = {}
        finally:
            conn.close()

    tally = scope_mod.counts()
    lines = [
        "MIGRATION SCOPE — what this engine moves",
        "",
        "  [+] FULL     high fidelity",
        "  [~] PARTIAL  migrated with a named fidelity loss",
        "  [-] NONE     not migrated by this engine",
        "",
    ]
    for svc in scope_mod.SERVICES:
        t = tally.get(svc, {})
        lines.append(f"  {svc:<10} full {t.get('FULL', 0):>2}   "
                     f"partial {t.get('PARTIAL', 0):>2}   none {t.get('NONE', 0):>2}")
    if volume.get("users"):
        lines += ["",
                  f"  Discovered volume: {volume['files']:,} files, "
                  f"{volume['folders']:,} folders, {volume['native']:,} native docs, "
                  f"{_human_bytes(volume['bytes'])}, {volume['messages']:,} messages, "
                  f"max depth {volume['max_depth']}"]
    else:
        lines += ["", "  Discovered volume: run 'discover' to populate."]
    lines += scope_mod.as_text(width=100)
    return {"lines": lines, "totals": tally, "volume": volume}


def _human_bytes(n: int) -> str:
    n = int(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if n < 1024 or unit == "PB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} PB"


def available_job_logs() -> list[dict]:
    """Every per-job transcript on disk, newest first.

    These are where a launched run's own stdout and stderr land -- so a
    traceback that kills a migration is in one of these files and in no
    other. Until this listed them, the only way to read one was to log in
    to the box.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.join(here, "logs", "jobs")
    out: list[dict] = []
    for account in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        folder = os.path.join(root, account)
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".log"):
                continue
            full = os.path.join(folder, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            out.append({"account": account, "job": name[: -len(".log")],
                        "bytes": st.st_size, "modified": st.st_mtime})
    out.sort(key=lambda r: r["modified"], reverse=True)
    return out


def job_pids() -> set[int]:
    """Every pid a job runs under: registered with job_admission, or one ps sees."""
    pids = {r["pid"] for r in job_admission.list_active() if r.get("pid")}
    return pids | {int(p["pid"]) for p in _external_processes() if p.get("pid")}


def host_busy() -> list[str]:
    """What a service restart would kill -- sync_vps.sh's rule, in one place here."""
    import host_ops
    busy = [f"{r['job_name']} (account {r['account_id']}, pid {r['pid']})"
            for r in job_admission.list_active()]
    seen = {r["pid"] for r in job_admission.list_active()}
    busy += [f"{p.get('name')} (pid {p['pid']})" for p in _external_processes()
             if int(p["pid"]) not in seen]
    return busy + host_ops.unfinished_repairs()


def deploy_status() -> dict:
    """What this server runs, every deploy sync_vps.sh recorded on it (logs/deploys.jsonl,
    newest first), and what a restarting deploy would stop right now (host_busy). The
    Deploy page knew only its own laptop-era form, and said "No deploys recorded" after
    five deploys in a day."""
    from datetime import datetime, timezone
    stamp = os.path.join(HERE, "DEPLOYED_COMMIT")
    try:
        with open(stamp, encoding="utf-8") as fh:
            commit = fh.read().strip()
        at = datetime.fromtimestamp(os.path.getmtime(stamp), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        commit, at = "", None
    history = []
    try:
        with open(os.path.join(HERE, "logs", "deploys.jsonl"), encoding="utf-8") as fh:
            for line in fh:
                try:
                    history.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return {"commit": commit, "deployedAt": at, "history": history[::-1][:50], "busy": host_busy()}


LOG_MATCH_CAP = 300


def _search_log(lines: list[str], q: str, context: int = 2) -> dict:
    """Every line holding q (case-insensitive), with a little context -- what
    `grep -n -C2` over SSH answered, over the WHOLE file, not just its tail."""
    needle = q.lower()
    hits = [i for i, line in enumerate(lines) if needle in line.lower()]
    return {"q": q, "total": len(hits),
            "matches": [{"line": i + 1,
                         "before": lines[max(0, i - context):i],
                         "text": lines[i],
                         "after": lines[i + 1:i + 1 + context]}
                        for i in hits[-LOG_MATCH_CAP:]]}


def logs_payload(job: str = "", account: str = "", q: str = "") -> dict:
    """Tail of the engine's own log file (what main.py writes), or -- with q --
    every matching line in the whole file."""
    from config import Settings

    # A named job reads its own transcript instead of the shared engine log.
    # Resolved through job_log_path so there is exactly one place that knows
    # the layout -- a second copy of it is how two other bugs happened today.
    if job:
        acct = None
        if account and account != "_none":
            try:
                acct = int(account)
            except ValueError:
                acct = None
        path = job_log_path(acct, job)
    else:
        path = Settings().log_file
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return {"path": path, "lines": ["(no log file yet)"],
                "jobs": available_job_logs()}
    out = {"path": path, "lines": lines[-600:], "jobs": available_job_logs()}
    if q.strip():
        out["search"] = _search_log(lines, q.strip())
    return out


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


def groq_api_key() -> str:
    from wizard import load_env

    return load_env(ENV_PATH).get("GROQ_API_KEY", "")


def save_groq_key(key: str) -> str:
    """Persist the Groq API key to env.sh, case-preserved."""
    key = (key or "").strip()
    if not key:
        return "Groq API key is required"
    write_config_raw({"GROQ_API_KEY": key})
    return ""


def _groq_analyze_log(tail: str, prompt: str, key: str) -> tuple[str, str]:
    """
    Send the log tail to Groq and return (markdown_summary, error).
    Uses urllib only — this file is deliberately stdlib-only.
    """
    url = "https://api.groq.com/openai/v1/chat/completions"
    system = (
        "You are a migration engineer's diagnostic assistant. The user runs a "
        "Google Workspace data migration. You are given the tail of its log "
        "and the run's headline metrics. Produce a concise, actionable "
        "summary in Markdown with three sections if any content matches: "
        "**Status** (one or two lines: healthy or not, and why), **Errors** "
        "(every distinct FAILED/WARNING line, deduplicated, with the count "
        "and the one-line cause), and **Benchmark** (rates, latencies, "
        "progress). If there is nothing notable, say so in one line. Do not "
        "invent failures. Quote the actual log lines when you cite something."
    )
    body = json.dumps({
        "model": GROQ_MODEL,
        "temperature": 0,
        "max_tokens": 700,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": f"{prompt}\n\n---- LOG TAIL ----\n{tail}"},
        ],
    }).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return "", f"Groq API error {exc.code}: {detail or exc.reason}"
    except Exception as exc:  # noqa: BLE001 - network/urllib failures
        return "", f"could not reach Groq: {exc}"
    try:
        return data["choices"][0]["message"]["content"], ""
    except (KeyError, IndexError, TypeError):
        return "", f"unexpected Groq response: {str(data)[:200]}"


def _groq_run_summary() -> str:
    """The headline numbers the panel always sends alongside the log tail."""
    parts = []
    try:
        payload = snapshot_payload()
        t = (payload.get("snapshot") or {}).get("totals") or {}
        parts.append(
            f"- Progress: {t.get('items_done', 0)}/{t.get('items_expected', '?')} "
            f"items, {t.get('users_done', 0)}/{t.get('users', 0)} users, "
            f"{t.get('items_failed', 0)} failed, {t.get('bytes_moved', 0)} bytes moved"
        )
    except Exception:  # noqa: BLE001 - a metrics hiccup must not kill the panel
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    try:
        import metrics

        s = metrics.METRICS.snapshot()
        if s.get("calls"):
            parts.append(
                f"- API: {s['calls']:,} calls, {s['requests_per_sec']:.2f} req/s "
                f"across {s['workers']} workers, p50 {s['p50'] * 1000:.0f}ms "
                f"p95 {s['p95'] * 1000:.0f}ms p99 {s['p99'] * 1000:.0f}ms, "
                f"{s['retries']:,} retries, {s['failures']:,} failures"
            )
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    return "\n".join(parts)



# Where the launch toggles live between restarts. They were in memory only,
# which was fine when they meant "dry run" and "which services" and a restart
# losing them was survivable. It stopped being fine once they decide who
# carries the mail: a deploy silently moved the migration back to the engine
# path, and nothing on the page said the choice had been undone.
_RUN_STATE_PATH = os.path.join(os.path.dirname(ENV_PATH), "run_state.json")


def _save_run_state() -> None:
    try:
        tmp = _RUN_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(_RUN_STATE, fh)
        os.replace(tmp, _RUN_STATE_PATH)          # atomic; never a half file
    except OSError as exc:                        # noqa: BLE001
        # A read-only or full disk must not take the endpoint down with it --
        # the toggle still applies to this process, it just will not survive.
        log.warning("could not persist run state: %r", exc)


def _load_run_state() -> None:
    """Merge the saved choices over the defaults.

    Merged rather than replaced, so a key added in a later version gets its
    default instead of being absent, and a file written by an older one does
    not resurrect a setting that no longer exists.
    """
    try:
        with open(_RUN_STATE_PATH, encoding="utf-8") as fh:
            saved = json.load(fh)
    except (OSError, ValueError):
        return
    if not isinstance(saved, dict):
        return
    for k, v in saved.items():
        if k not in _RUN_STATE:
            continue                              # dropped setting; ignore it
        if isinstance(_RUN_STATE[k], dict) and isinstance(v, dict):
            _RUN_STATE[k].update(
                {sk: sv for sk, sv in v.items() if sk in _RUN_STATE[k]})
        elif type(v) is type(_RUN_STATE[k]):
            _RUN_STATE[k] = v


def set_toggles(body: dict) -> dict:
    """Apply the launch toggles sent by the toolbar."""
    dry = body.get("dry_run")
    if dry is not None:
        _RUN_STATE["dry_run"] = bool(dry)
    rewrite = body.get("rewrite_drive_links")
    if rewrite is not None:
        if rewrite and _RUN_STATE.get("mail_transport") == "dms":
            # Refused rather than accepted-and-ignored: under DMS this
            # setting has no code path to run in.
            _RUN_STATE["rewrite_drive_links"] = False
            _RUN_STATE["last_note"] = (
                "Drive-link rewriting needs the engine to carry the mail. "
                "Switch 'Mail carried by' to This engine first.")
        else:
            _RUN_STATE["rewrite_drive_links"] = bool(rewrite)
            _RUN_STATE.pop("last_note", None)
    redo = body.get("redo_unrewritten_links")
    if redo is not None:
        if redo and not _RUN_STATE.get("rewrite_drive_links"):
            # Refused rather than accepted-and-ignored: with rewriting off a
            # redo trashes the target copy and inserts an identical one.
            _RUN_STATE["redo_unrewritten_links"] = False
            _RUN_STATE["last_note"] = (
                "Redo needs Drive-link rewriting on -- otherwise it would "
                "replace each message with an identical copy. Turn rewriting "
                "on first.")
        else:
            _RUN_STATE["redo_unrewritten_links"] = bool(redo)
            _RUN_STATE.pop("last_note", None)
    users = body.get("users")
    if users is not None:
        _RUN_STATE["users"] = str(users).strip()
    transport = body.get("mail_transport")
    if transport in ("engine", "dms", "split"):
        _RUN_STATE["mail_transport"] = transport
        if transport == "split":
            # Split exists to rewrite links, so it turns rewriting on rather
            # than leaving the operator to discover the combination that
            # makes it worth doing.
            _RUN_STATE["rewrite_drive_links"] = True
            _RUN_STATE["last_note"] = (
                "Drive-link rewriting turned on: split mode migrates only the "
                "mail that carries a link, which is the mail worth rewriting. "
                "Run the engine pass first, then the DMS import -- DMS dedupes "
                "on Message-ID, so it will skip what the engine already moved.")
        elif transport == "dms" and _RUN_STATE.get("rewrite_drive_links"):
            # DMS never passes a message through gmail_engine -- Google
            # copies the bytes and we never hold them -- so link rewriting
            # cannot run at all under it. Leaving the switch on would be a
            # flag that silently does nothing, which is the failure the
            # ordering guard exists to prevent; making it off and saying so
            # is the honest version of the same rule.
            _RUN_STATE["rewrite_drive_links"] = False
            _RUN_STATE["last_note"] = (
                "Drive-link rewriting was turned off: DMS hands the mail to "
                "Google, so nothing here ever holds a message to rewrite. "
                "Links in DMS-imported mail keep pointing at the source.")
        else:
            _RUN_STATE.pop("last_note", None)
    days = body.get("delta_days")
    if days is not None:
        try:
            _RUN_STATE["delta_days"] = max(1, int(days))
        except (TypeError, ValueError):
            pass
    svcs = body.get("services")
    if isinstance(svcs, dict):
        for k in _RUN_STATE["services"]:
            if k in svcs:
                _RUN_STATE["services"][k] = bool(svcs[k])
    _save_run_state()
    return {"ok": True, "toggles": dict(_RUN_STATE)}


def _account_env(account_id: int | None, base: dict | None = None) -> dict:
    """Point a child process at one account's tenants and ledger.

    Every ACTIONS button ran with plain gcloud_env(), which is env.sh --
    so a signed-in tenant pressing "Check seed accounts" got a report about
    c.example.com, the placeholder domain, and five users named alice
    through erin that have never existed. Confirmed live from the UI:

        Checking 5 account(s) in c.example.com as admin@c.example.com ...
          MISS alice@c.example.com -> invalid_grant

    while that account's own source tenant was source.rohitrokaya.com.np
    with 201 users. Everything the buttons did -- discover, provision,
    migrate, verify, report -- was aimed at the same wrong place.

    Both sides, because these actions span them: migrate reads source and
    writes target, and a half-overlaid environment is how you migrate one
    tenant's users into another tenant's placeholder.

    NOTE: this sets MIGRATION_DB, so a child pointed here must NOT also be
    passed --account-id -- control_plane_db._db_path() is Settings().db_path
    and would follow it into the per-account ledger looking for
    tenant_configs. See wipe_target_argv.
    """
    env = dict(base) if base is not None else gcloud_env()
    if account_id is None:
        return env
    from config import Settings

    st = Settings(account_id=account_id)
    env.update(SOURCE_DOMAIN=st.source_domain, TARGET_DOMAIN=st.target_domain,
               SOURCE_ADMIN=st.source_admin, TARGET_ADMIN=st.target_admin,
               SOURCE_SA_KEY=st.source_sa_key, TARGET_SA_KEY=st.target_sa_key,
               MIGRATION_DB=st.db_path)
    return env


DWD_ENV_FILE = os.getenv("BITPORT_DWD_ENV", "/etc/bitport/dwd.env")


DMS_PILOT_MAX_USERS = 5


def _dms_pilot_argv(account_id: int | None, body: dict, argv: list) -> tuple[list, str]:
    """A DMS import for a FEW users, optionally as a fresh import: `users` (source addresses, each one of this
    account's own) and `fresh`. A fresh import deletes the console's finished import first, so it is allowed
    only for a short list, never for a whole tenant from a button. Without `users` the argv is unchanged."""
    users = [str(u).strip().lower() for u in (body.get("users") or []) if str(u).strip()]
    fresh = bool(body.get("fresh"))
    if not users:
        return argv, ("a fresh import needs the users it is for" if fresh else "")
    if len(users) > DMS_PILOT_MAX_USERS:
        return argv, f"a pilot import takes at most {DMS_PILOT_MAX_USERS} users"
    from config import Settings
    from db import MigrationDB
    db = MigrationDB(Settings(account_id=account_id).db_path)
    try:
        ledger = {r["source_email"].lower(): r["target_email"] for r in db.all_identities() if r["entity_type"] == "user"}
    finally:
        db.close()
    unknown = [u for u in users if u not in ledger]
    if unknown:
        return argv, "not users of this account: " + ", ".join(unknown)
    import csv
    import hashlib
    rows = sorted((u, ledger[u]) for u in users)
    tag = hashlib.sha256("\n".join(",".join(r) for r in rows).encode()).hexdigest()[:8]
    d = os.path.join(HERE, "logs", "dms", "_none" if account_id is None else str(account_id))
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"pilot-{len(rows)}u-{tag}.csv")
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(("source_email", "target_email"))
        w.writerows(rows)
    return argv + ["--identities", path] + (["--fresh-import"] if fresh else []), ""


def _ab_matrix_argv(account_id: int | None, body: dict, argv: list) -> tuple[list, str]:
    """The speed matrix takes exactly one of this account's own source users."""
    users = [str(u).strip().lower() for u in (body.get("users") or []) if str(u).strip()]
    if len(users) != 1:
        return argv, "name exactly one source user for the speed matrix"
    from config import Settings
    from db import MigrationDB
    db = MigrationDB(Settings(account_id=account_id).db_path)
    try:
        known = {r["source_email"].lower() for r in db.all_identities() if r["entity_type"] == "user"}
    finally:
        db.close()
    if users[0] not in known:
        return argv, "not a user of this account: " + users[0]
    return argv + ["--user", users[0]], ""


def _dms_env(account_id: int | None) -> dict:
    """Environment for the DMS browser run: the account's tenants plus a
    headless display and the admin login the Admin console requires.

    The super-admin password is not an API credential Bitport otherwise
    holds, so it lives in a root-only file (mode 600, outside the checkout)
    read only here, never passed on argv where `ps` could see it. DWD_EMAIL
    defaults to the account's target admin so only the secret needs storing.
    """
    env = _account_env(account_id)
    env.setdefault("DISPLAY", os.getenv("BITPORT_XVFB_DISPLAY", ":99"))
    env.setdefault("DWD_EMAIL", env.get("TARGET_ADMIN", ""))
    stored: dict[str, str] = {}
    try:
        with open(DWD_ENV_FILE, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    stored[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    # The file holds ONE pair's admin logins. They are used only for that pair: a login named for another
    # domain means the file is not this account's. Laid over whichever account asked, account 2's DMS got
    # account 3's source admin and typed account 3's target password into gorkhatweed's sign-in (8 Nov 2026).
    def _domain(address: str) -> str:
        return (address or "").rsplit("@", 1)[-1].strip().lower()
    src_ok = not stored.get("DWD_EMAIL_SOURCE") or _domain(stored["DWD_EMAIL_SOURCE"]) == (env.get("SOURCE_DOMAIN") or "").lower()
    tgt_ok = not stored.get("DWD_EMAIL") or _domain(stored["DWD_EMAIL"]) == (env.get("TARGET_DOMAIN") or "").lower()
    if src_ok and tgt_ok:
        env.update(stored)
    # The Admin console the DMS signs in to is the TARGET's, and dwd_helper
    # reads only the generic DWD_PASSWORD. Taking it from the side-specific key
    # means the file need not carry a generic one -- which admin_secrets would
    # also hand to a SOURCE-side sign-in as its fallback.
    if not env.get("DWD_PASSWORD") and env.get("DWD_PASSWORD_TARGET"):
        env["DWD_PASSWORD"] = env["DWD_PASSWORD_TARGET"]
    return env


def _phase_argv(base: list) -> list:
    """The phased run, limited to the services actually toggled on.

    phases.py takes --phase, so the toggles can drive it the same way they
    drive migrate. Without this the full-scope button always ran Gmail, and
    there was no way to say "everything except mail" from the UI -- which is
    exactly what you need when Google's own Data Import tool owns the
    mailboxes and the engine should not touch them.

    The phases are always named explicitly. They used to be gated
    indirectly through MIGRATE_CHAT/CONTACTS/TASKS in the environment, which
    meant the argv in the job log claimed to run every phase while the env
    quietly dropped three of them. Naming them makes the log match the run.

    An empty selection falls back to the unfiltered argv rather than
    silently migrating nothing.
    """
    on = [k for k in PHASE_ORDER if _RUN_STATE["services"].get(k)]
    if not on:
        return list(base)
    argv = list(base)
    for k in on:
        argv += ["--phase", k]
        if k == "drive":
            # shared drives are Drive data with no owning user, so they ride
            # with Drive rather than getting a checkbox of their own.
            argv += ["--phase", "shared_drives"]
    return argv


def _action_argv(name: str) -> list:
    """Fixed argv for most actions; migrate/delta follow the launch toggles
    (dry-run + selected services), exactly like the TUI's m/x keys."""
    spec = ACTIONS[name]
    if name in ("phased_migrate", "phased_count_only"):
        return _phase_argv(spec["argv"])
    if name not in _LAUNCH_KEYS:
        return list(spec["argv"])
    chosen = [k for k, v in _RUN_STATE["services"].items() if v]
    # Only full DMS takes gmail off the engine. Split needs the engine to run
    # gmail -- that is the half doing the rewriting.
    if _RUN_STATE.get("mail_transport") == "dms" and "gmail" in chosen:
        # DMS owns the mail, so the engine must not also copy it. Enforced
        # here rather than trusted to whoever set the service switches: the
        # duplicate this prevents is one a user sees in their own inbox.
        chosen = [c for c in chosen if c != "gmail"]
    argv = [PY, "main.py", "migrate" if name == "migrate" else "delta"]
    if chosen:
        argv += ["--services", ",".join(chosen)]
    if name == "delta":
        argv += ["--days", str(_RUN_STATE.get("delta_days") or 2)]
    for u in [x.strip() for x in (_RUN_STATE.get("users") or "").split(",")]:
        if u:
            argv += ["--user", u]
    if _RUN_STATE["dry_run"]:
        argv.insert(2, "--dry-run")
    return argv


def _launch_env(base: dict) -> dict:
    """Toggles that travel as environment rather than argv.

    main.py has no --rewrite-drive-links flag; the engine reads the setting
    off Settings(), which reads the environment. Threading it through here
    keeps the toggle a per-run choice instead of something that has to be
    edited into env.sh by hand and then remembered about.
    """
    env = dict(base)
    env["REWRITE_DRIVE_LINKS"] = (
        "true" if _RUN_STATE.get("rewrite_drive_links") else "false")
    env["MAIL_ONLY_WITH_LINKS"] = (
        "true" if _RUN_STATE.get("mail_transport") == "split" else "false")
    env["REDO_UNREWRITTEN_LINKS"] = (
        "true" if _RUN_STATE.get("redo_unrewritten_links") else "false")
    return env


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
        # Deliberately NOT --account-id, exactly as wipe_target_argv
        # explains: _account_env has already set MIGRATION_DB to this
        # account's ledger, and a child told to resolve an account
        # follows MIGRATION_DB there looking for tenant_configs, a table
        # that only lives in the control-plane database.
        #
        #     sqlite3.OperationalError: no such table: tenant_configs
        #
        # Reproduced here on the first real call, in a file that already
        # carried the warning. The env above carries this account's
        # domain, admin and key, which is everything the child needs.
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
