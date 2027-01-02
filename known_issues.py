"""
known_issues.py
===============
Every kind of one-to-one finding seen on a real migration, with why it happens and
how it is fixed -- and a record of each time one was fixed.

`classify` tags each finding in verification_repair_queue with its kind. When a fresh,
complete check no longer finds it, the row turns RESOLVED and one line is appended to
`issue_fix_log` (who, what, how it was fixed, when): the durable answer to "was this
fixed, and how". A kind marked `auto` has a repair the account's repair policy runs on
its own the next time the kind is found (verification_repairs.scoped_repair); the rest
say who has to act. Kinds were taken from dharan.gov.np -> mdharan.com (2026-10-23).
"""
from __future__ import annotations

import json

# id, service, matches(text) on the finding's own words, title, cause, fix, auto
ISSUES = [
    ("drive.edit_not_carried", "drive", lambda t: "the new one's version was kept" in t or "Google offers no way to bring that into" in t,
     "Edited in the old Workspace, and the copy was left as it is",
     "Somebody edited the copy after Bitport last wrote it, or the file is a Form or a drawing, which no catch-up can write "
     "(drive_engine._maybe_delta_update, lesson 210).",
     "A person compares both, adds what is missing and says on the page that it is fine as it is (lesson 330).", False),
    # First: everything else about such a file (its bytes, time, native structure) is its newer version.
    ("drive.edited_on_source", "drive", lambda t: "edited on the source after the copy" in t,
     "Edited in the old Workspace since the last copy",
     "The client still works in the old Workspace: the file changed after Bitport copied it (infinexcreation.com, "
     "27 Dec 2026, lesson 144).",
     "None to repair: the next catch-up (a Delta) copies the new version.", True),
    ("gmail.labels_added", "gmail", lambda t: "labels added on the target" in t,
     "Gmail added a label the source email does not have",
     "Inserted as SENT only, Gmail on the new tenant filed it as received mail (INBOX, "
     "or a category tab): the sender address is the OLD domain's, not the account's own.",
     "Remove the extra labels on the target copy (repair.repair_verified_gmail_labels); "
     "new mail is corrected as it is written (migration_checks.verify_written_mail).", True),
    ("gmail.dms_reconcile_mismatch", "gmail", lambda t: "DMS destination content or labels did not match" in t,
     "A message the DMS delivered differs from the source in content or labels",
     "Split mail's reconciliation compares each DMS-delivered copy with the source; Google's import can file labels "
     "differently or alter a message (fp2 run 15: 6 on t03).",
     "Reconciled by split_mail (labels realigned, a content mismatch re-inserted from the source); listed when it cannot.", True),
    ("gmail.labels_missing", "gmail", lambda t: "labels missing on the target" in t or "unread state differs" in t,
     "A label or read state did not come across",
     "Label mapping or a later change on the target.",
     "Add the missing labels / read state on the target copy (same repair).", True),
    ("gmail.no_message_id", "gmail", lambda t: "Missing Message-ID" in t,
     "Old email with no Message-ID header",
     "Nothing to look the copy up by, so it was not inserted blind (duplicate risk).",
     "Match by the whole MIME tree's hash against every unclaimed target email; an exact "
     "match is adopted, without one it is inserted like any other (mail_identity.landed).", True),
    ("gmail.unmapped_source", "gmail", lambda t: "UNMAPPED_SOURCE" in t or "has no migration mapping" in t,
     "Source email with no copy",
     "Arrived after the run, or the run stopped before it.",
     "Copied by the missing-mail repair (repair.repair_verified_missing_mail) or the delta.", True),
    ("gmail.old_drive_links", "gmail", lambda t: "Drive links still open the old file" in t,
     "An email still links to the old copy of a file",
     "Google's import moved the email as it was, so a Drive link in it opens the old Workspace's file although that "
     "file has a copy here; it stops working when the old Workspace goes (designzgenius.com: 14, lesson 169).",
     "dms_link_rewrite.py replaces each such email with one whose links open the copies; it deletes the old email after "
     "reading the new one back, so the operator runs it.", False),
    ("gmail.draft_differs", "gmail", lambda t: "draft differs: " in t or "draft not on the target" in t,
     "A draft differs from the old one, or is gone",
     "Somebody wrote on it, sent it or deleted it in the new mailbox, or it changed in the old one since.",
     "Left to the person. A catch-up brings the old one's change where nobody wrote on the new one.", False),
    ("gmail.body_link_copy", "gmail", lambda t: "body differs" in t,
     "Email body differs",
     "Usually Bitport's own Drive-link rewrite pointing at one of several copies of a file "
     "shared with many users; otherwise a real content difference.",
     "Checker accepts any genuine copy (verify_sample.copy_lookup, 2026-10-23); what remains "
     "is a real difference for a person.", False),
    ("chat.attributed", "chat", lambda t: "posted by the user with an attribution" in t,
     "Chat message re-posted with an attribution",
     "The sender is a bot (e.g. Drive notifications) or has no account on the target; Chat lets "
     "nobody post as them, so the user posts the same text prefixed \"[originally from ...]\".",
     "None possible through the Chat API. Text and order are intact; listed in the final report.", False),
    ("chat.space_type", "chat", lambda t: "Chat conversation type differs" in t,
     "A direct message became a group chat",
     "Chat's import mode can only create spaces and group chats; a DIRECT_MESSAGE cannot be "
     "imported, so the conversation lands as a two-person group chat (measured 2026-10-31).",
     "None possible through the Chat API: chat messages, order and times are intact. Listed in the final report.", False),
    ("chat.members", "chat", lambda t: "Chat participants differ" in t,
     "A Chat participant did not come across",
     "A bot or app (e.g. Drive notifications) cannot be added to an imported space; any other "
     "difference is a member's role or state.",
     "None possible for a bot. A missing person is added by the missing-member repair when one exists; listed otherwise.", False),
    ("chat.sender", "chat", lambda t: "Original Chat sender identity was not reproduced" in t,
     "A Chat message's sender is the migrating user",
     "Same cause as an attributed chat message: Chat lets nobody post as a bot or an account that is "
     "not on the target, so the thread check sees the user as sender.",
     "None possible through the Chat API; the text carries \"[originally from ...]\".", False),
    ("chat.text", "chat", lambda t: "Chat text differs" in t,
     "Chat message text differs",
     "A real text difference (link rewrite or edit).",
     "Inspect; re-post if needed.", False),
    ("tasks.untitled", "tasks", lambda t: "'(untitled)'" in t,
     "Untitled task got the title \"(untitled)\"",
     "An old engine rule; Google accepts an empty title (measured 2026-10-23).",
     "Patch the title back to empty (finding_repairs.repair_tasks); the engine keeps it empty now.", True),
    ("drive.external_copy_review", "drive", lambda t: "retained fallback has other grants" in t.lower()
        or ("external fallback has unreviewed sharing" in t.lower()
            and "external original shortcut missing" not in t.lower()),
     "An external file's retained fallback has unreviewed sharing",
     "The fallback copy has grants beyond its target owner, so its intended recipients are not established.",
     "Needs a person: review the fallback's target grants and decide who should retain access. The original and fallback "
     "are left unchanged; the separate original shortcut can still be repaired automatically.", False),
    ("drive.external_copy", "drive", lambda t: ("external_access" in t.lower()
        or "external original shortcut missing" in t.lower()
        or "original access inspection failed" in t.lower()
        or "visible source parent has no mapped target folder" in t.lower()),
     "A file owned outside the source organisation, delivered as the user's own copy",
     "Its owner is outside the migration: the original keeps its owner and sharing, which the old address cannot pass "
     "on; the user gets a copy with the same content (dharan.gov.np, 1,132 findings on 42 users, 23 Nov 2026).",
     "Create or move the target shortcut to the original's corresponding target folder. A fallback with extra grants "
     "is left unchanged and listed for a person to review; if the source parent has no target mapping, map it and "
     "rerun placement. The outside owner controls original access.", True),
    ("drive.copy_unrecorded", "drive", lambda t: "copyResolution" in t
        and '"type": "external_access"' not in t.lower(),
     "A matching target copy exists without a ledger mapping",
     "An earlier copy landed, but the run or verification did not record its source-to-target mapping.",
     "Adopt only one target copy whose content is freshly proven equal (finding_repairs.repair_unrecorded_copies); "
     "zero or multiple matches remain listed for a person.", True),
    ("drive.sheets_scope", "drive", lambda t: "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in t or "insufficient authen" in t,
     "A Sheet could not be read for comparison",
     "The checker used a Sheets method Google allows only with write access; the source grant is read-only.",
     "Checker reads with spreadsheets.get + ranges (native_repair.read_sheet, 2026-10-23); rechecked.", True),
    ("drive.embedded_images", "drive", lambda t: "Embedded image bytes" in t,
     "A Doc/Slide with images could not be compared",
     "Image URLs are signed per read, so they never match.",
     "Checker compares each image by the hash of its bytes (native_fidelity._hash_images, 2026-10-23).", True),
    ("drive.form_relinked", "drive", lambda t: "copied Form is relinked" in t,
     "A responses Sheet has one tab more than the source",
     "Linking a copied Form to its copied responses Sheet makes Google add an empty "
     "\"Form Responses\" tab; no API links a Form, and no link adds none.",
     "None: the operator chose a linked Form over an identical Sheet (2026-10-24). Done by "
     "form_relink.py as the target admin, in repair's \"form links\" step, or by hand. Said only when nothing else in "
     "the Sheet differs: its other tabs are compared and repaired as any Sheet's (lesson 219).", False),
    ("drive.native_structure", "drive", lambda t: ("native document content, formatting or structure differs" in t.lower()
                                                 or "native sheet entered values, formatting, or structures differ" in t.lower()
                                                 or "native sheet cell content/style differs" in t.lower()
                                                 or "native sheet structures differ" in t.lower()
                                                 or "non-cell native sheet features differ" in t.lower()
                                                 or "protectedranges" in t.lower()
                                                 # the same round trip judged by Google's rendering (native_fidelity)
                                                 or " renders differently" in t.lower()),
     "Doc/Slide structure differs from the source",
     "A copy or later edit left a readable native structure different; supported Sheet protection-editor residue can "
     "be removed without changing the source.",
     "Remove target-only protected-range editors after comparing source and target structure; unsupported structure "
     "differences remain listed for a person.", True),
    ("calendar.guest_cancelled_on_target", "calendar", lambda t: "status: 'confirmed' -> 'cancelled'" in t,
     "A guest's copy is cancelled on the target while the meeting is live on the source",
     "The guest's copy was deleted on the target (a reset, or the person) and Google recorded a decline on the "
     "organiser's copy; the guest's re-migrated copy then lands cancelled, and accepting or patching it does not "
     "undo it (a. -> b., F-disk, 13 Dec 2026: t10's copy of p030's meeting; lessons 46, 67).",
     "Repair removes the guest from the organiser's copy and adds them back with their source reply, telling nobody "
     "(finding_repairs.readd_cancelled_guests); only for an organiser on the target.", True),
    ("calendar.cancelled_on_source", "calendar", lambda t: "status: 'cancelled' -> 'confirmed'" in t
                                                      or 'status: \'cancelled\' -> \'confirmed\'' in t,
     "An event cancelled on the source is still on the target",
     "The event was cancelled (deleted) on the source after its copy was made. A Delta never deletes on the target "
     "-- only the Mirror proposes a deletion, held for a person -- and it lists source events without deleted ones "
     "(a. -> b., P5.7 rounds a1/a2: 69 events read 'unclassified').",
     "Named, not repaired, by the product's rule: delete it on the target by hand, or let a Mirror propose it.", False),
    ("calendar.event_differs", "calendar", lambda t: '"diffs"' in t and '"scope"' not in t,
     "An event's copy says something else than the event",
     "Until lesson 244 a colour, a repeat or \"free\" taken off an event stayed on its copy, and no catch-up looks at "
     "an event again that reads as carried. In an account somebody works in it can be their own change.",
     "Repair brings the copy in step, telling nobody (finding_repairs.repair_calendar); not by itself in an account "
     "somebody already works in.", True),
    ("calendar.extra_grant", "calendar", lambda t: "extra calendar grant on target" in t,
     "Somebody can open a calendar in the new account who could not in the old one",
     "Given there by its owner, or ended in the old account where Bitport did not give it.",
     "Left to the calendar's owner: Bitport takes away only what it gave.", False),
    ("calendar.grant_missing", "calendar", lambda t: "calendar grant missing on target" in t,
     "Somebody who could open a calendar cannot open it in the new account",
     "Taken away there after the run, or the person had no account yet when the calendar was migrated.",
     "Repair gives it, telling nobody (finding_repairs.repair_calendar); not by itself in an account somebody already "
     "works in.", True),
    ("calendar.settings", "calendar", lambda t: '"calendar-settings"' in t or '"subscription"' in t,
     "A calendar's name, colour, reminders or place in the list differs",
     "Changed on either side since the run.",
     "Repair sets it as in the old account (finding_repairs.repair_calendar); not by itself in an account somebody "
     "already works in.", True),
    ("calendar.missing_on_target", "calendar", lambda t: '"why"' in t and ("list entry is missing" in t or "not on the target" in t),
     "A calendar or an event is gone from the new account",
     "Deleted there after the run.",
     "Repair makes the calendar again with its events, or the event alone (finding_repairs.repair_calendar); not by "
     "itself in an account somebody already works in.", True),
    ("drive.script_project", "drive", lambda t: "script project differs:" in t.lower(),
     "An Apps Script project's source files differ",
     "The project's file names, types or code differ between the source and target.",
     "Needs a person: compare the Apps Script source files and reconcile them on the target. Automatic repair is not enabled because the migration's target grant does not include the Apps Script project-write scope.", False),
    ("drive.form_upload_question", "drive", lambda t: "file-upload question" in t.lower()
        and "not carried" in t.lower(),
     "A Form file-upload question was not carried",
     "The Forms API cannot create this question type.",
     "Added back in the Form's editor as the target admin by repair's \"form editor\" step (form_editor.py, lesson 133), "
     "then read back; without a kept target admin login, a person adds it in the editor.", True),
    ("drive.sheet_tabs", "drive", lambda t: "sheet tabs differ; lossless tab repair must preserve existing gid references" in t.lower(),
     "Sheet tabs differ and existing links depend on their IDs",
     "A tab rebuild could change gid references already used by people or content.",
     "Needs a person: compare the tabs and preserve existing gid references while reconciling them.", False),
    ("drive.form_untitled", "drive", lambda t: "source form has no title" in t.lower(),
     "The source Form has no title",
     "A Form can have only a file name. Google's Forms API requires a title to create or update one (\"info.title "
     "was not provided\"), so its copy shows the file name as its title (infinexcreation.com, 26 Dec 2026).",
     "The title is cleared in the Form's editor (it saves it empty) by repair's \"form editor\" step (form_editor.py, "
     "lesson 133), then read back; without a kept target admin login, a person clears it.", True),
    ("drive.form_title", "drive", lambda t: "form title differs" in t.lower(),
     "A copied Form has a different title",
     "The Forms rebuild or a later target edit left its title different from the source.",
     "Set only the target Form title to the freshly read source title with the Forms API, then read it back.", True),
    ("drive.content_export", "drive", lambda t: "content differs when exported" in t,
     "Exported content differs",
     "Rebuild differences or a later edit.",
     "Content re-applied on the target where supported (finding_repairs.repair_drive).", True),
    ("drive.shortcut_target", "drive", lambda t: "shortcut target differs" in t,
     "Shortcut points at a different copy",
     "The file was handed to a colleague in the old Workspace after it was migrated, and has another current copy since; "
     "or its copy was lost and made again.",
     "A shortcut cannot be pointed at something else: repair makes it again (finding_repairs.recopy_missing_drive). Any "
     "current copy of the file is right (verification_coverage).", True),
    ("drive.item_absent", "drive", lambda t: "absent from target inventory" in t,
     "A mapped item is not on the target",
     "Live: a shortcut to a colleague's file, skipped when this user's own copy did not exist.",
     "Engine resolves to any copy of the target file; repair re-walks the user's Drive "
     "(repair.unresolved_shortcut_users -> retry_drive_stragglers).", True),
    # Also before drive.mtime: a removed grant moves the file's time too, and the grant is what to put back.
    ("drive.grant_missing", "drive", lambda t: "grant missing on the target" in t and "target: ['group'" not in t,
     "A share did not come across",
     "A grant refused or skipped during the run.",
     "Re-apply the grant on the target (finding_repairs._repair_grants).", True),
    # Before drive.mtime: an edit on the source changes the bytes AND the time, and the bytes are the kind
    # (campaign, 19 Nov 2026: an edited file read 'Modified time differs', so its fix was the wrong one).
    ("drive.content_changed", "drive", lambda t: "MD5 differs" in t or "size differs" in t,
     "File bytes differ",
     "The bytes differ and the ledger has no later version of the source on record: a copy that went wrong, or an "
     "edit it cannot date (live: an xlsx edited 10-21, copied 10-17). An edit it can date is drive.edited_on_source.",
     "A person: delete the wrong copy on the target, and repair copies the file again (drive.missing_on_target); a "
     "delta copies only what changed on the source.", False),
    ("drive.mtime", "drive", lambda t: "modified time not preserved" in t,
     "Modified time differs",
     "A later write on the target moved it, or the source was edited after the copy.",
     "Put back on the target (repair.fix_modified_times) -- unless the source changed after the "
     "copy: then the delta brings the edit (editedOnSource).", True),
    ("drive.settings", "drive", lambda t: "setting not carried: " in t,
     "A file or folder lost one of its settings",
     "The old one has a star, a description, a folder colour, a lock, or a rule on who may open, download or share it, and "
     "its copy has not: Google refused it when the copy was made, or it was changed since, on either side. Until lesson "
     "263 nothing compared them, so such a copy read as identical; until 269 the star and the colour somebody gives an item "
     "they do not own were never carried.",
     "Put on the copy (finding_repairs.repair_drive); in an account somebody already works in only when a person orders "
     "the repair, for it may be their own change. A star or a colour on a colleague's item or in a shared drive comes with "
     "the next Drive pass (repair.carry_marks), once.", True),
    ("drive.group_grant", "drive", lambda t: "grant missing on the target: ['group'" in t,
     "A group's share did not come across",
     "The group does not exist on the target. Classroom-made groups are hidden from the "
     "Directory API, so their members cannot even be read.",
     "None automatic: create the group on the target or share with its people by hand.", False),
    ("drive.ab_test_residue", "drive", lambda t: bool(__import__("re").search(r"-ab\w*-\d+@", t)),
     "A grant to a throwaway A/B test account",
     "The A/B benchmark created 28 accounts on the target (…-ab1-<time>@, …-ab1t-…) and left sharing with them on "
     "some files, so the check sees grants nobody migrated (account 3, 8 Nov 2026). Not a migration fault.",
     "DOCUMENTED, left by the operator's choice (8 Nov 2026): the accounts stay (deleting them would hold their "
     "licences for about 20 days). Removing them, or their grants, clears it.", False),
    # The rest of dharan's 438 'unclassified' Drive findings (2026-10-24).
    ("drive.unmapped_source", "drive", lambda t: "UNMAPPED_SOURCE" in t,
     "A source file has no copy",
     "Live: a personal account's file inside the user's own folder -- the walk listed only the "
     "user's own files, and shared-with-me shows only direct shares. (Bitport's own copies and "
     "reasoned skips used to be counted here too; the checker no longer does. The migration's own "
     "manifest did too until 8 Nov 2026: our target copies, shared back to the source user by a "
     "server-side copy, were listed as source files owed a copy -- 14 for environment@, 243 for "
     "it.department@.)",
     "The walk copies such files in place (drive_engine._sync_outsiders_here); repair re-walks "
     "the user's Drive and retires queued rows that were our own target copies or are gone from the "
     "source (verification_repairs.reconcile_target_copies).", True),
    ("drive.office_compared_as_native", "drive", lambda t: "must not be an Office file" in t,
     "An Office file could not be compared",
     "Word's mimeType ends in '.document' and PowerPoint's in '.presentation': the checker sent "
     "them to the Docs/Slides API.",
     "Checker compares Office files by their bytes (verify_sample, 2026-10-24); rechecked.", True),
    ("drive.read_refused", "drive", lambda t: "RESOURCE_EXHAUSTED" in t or "HTTP 429" in t
                                             or "HTTP 500" in t or "(INTERNAL)" in t
                                             or "HTTP 503" in t or "(UNAVAILABLE)" in t,
     "Google refused or failed a read during the check",
     "Sheets allows 60 reads a minute per user; the Docs API sometimes answers 500 or 503. The "
     "check's own Sheets/Docs/Slides reads used to be paced per project only, so a big sheet "
     "burst past the per-user limit (info@s., 2026-11-01).",
     "Every content read is now paced per user as well (verify_sample._native_pace, "
     "native_repair.read_sheet's pace); nothing on either tenant is wrong, and the repair "
     "policy's next check reads it again.", True),
    ("drive.unverified_transient", "drive", lambda t: "UNVERIFIED_TRANSIENT_ERROR" in t or "retry budget" in t
                                                     or "circuit open" in t,
     "A document could not be read in time and is still unverified",
     "Google answered 5xx/429 (info@s., 2026-11-02: Docs 503 held item 326 of 1,403 for 27 minutes) or "
     "kept it waiting past the per-document retry budget, or the endpoint's breaker was cooling down. "
     "The document is neither identical nor different: it was not compared.",
     "Each one is queued (verification_unverified), retried after a cooldown in the same run and on "
     "every later run, and only a comparison that really happened clears it. The service stays "
     "INCOMPLETE until then; nothing is written to either tenant.", True),
    ("drive.shared_drive_unread", "drive", lambda t: "what lies in the shared drive" in t,      # after Google's passing refusals
     "A shared drive could not be compared",
     "Only somebody who is in a shared drive can read what lies in it, and nobody Bitport can act as is in this one any more, "
     "in the old or the new Workspace (lesson 268). After a domain switch the old accounts are deleted, and Google takes them "
     "off every drive.",
     "None by itself: Bitport lets nobody into a drive to compare it. The next check asks again.", False),
    ("drive.source_changed", "drive", lambda t: "Source changed during migration" in t,
     "The source changed while the user was copied",
     "Someone at the source edited the file during the run (the tripwire saw it).",
     "The delta (Mirror) copies the new version.", True),
    ("drive.duplicate", "drive", lambda t: "duplicateOf" in t,
     "Two copies of one file on the target",
     "A copy landed twice (an earlier interrupted run).",
     "Automatic, by the quarantine policy (finding_repairs.QUARANTINE_POLICY, the operator's rule of 6 Nov 2026): "
     "the extra copy is renamed in place -- same folder, sharing unchanged, the original untouched, reversible -- so "
     "the user keeps access and nothing is deleted. A copy whose content cannot be proven the same is left and "
     "listed for a person.", True),
    ("drive.comments", "drive", lambda t: any(f"comment {w}" in t for w in (
        "resolution differs", "anchor differs", "replies differ", "quotedFileContent differs", "thread missing or ambiguous"))
        or "extra target comment threads" in t,
     "Comments differ",
     "Drive cannot write a comment as its author, mark one resolved on create, or anchor it "
     "to the same text in a rebuilt Office file.",
     "None automatic beyond what the copy carried. Listed in the final report.", False),
    ("drive.comment_quote_escaped", "drive", lambda t: "comment quote escaped twice" in t,
     "A comment's quoted text shows extra '&amp;' escaping",
     "Drive HTML-escapes a comment's quote when it is written, and the engine posted the quote as read "
     "(already escaped), so each copy made before 15 Nov 2026 shows one more level.",
     "New copies send the quote un-escaped once (migration_comments.for_writing). Existing copies keep it: "
     "a quote cannot be edited, only the comment deleted and written again.", False),
    ("drive.grant_extra", "drive", lambda t: "extra grant on the target" in t,
     "Somebody has access to a copy, or is in a new shared drive, whom the old one does not let in",
     "Somebody in the new Workspace shared it, or the old one's share has ended and who ended it is not on record.",
     "None automatic: Bitport ends only the access it gave itself (lesson 229). Its owner decides.", False),
    ("drive.name_or_place", "drive", lambda t: any(w in t for w in (
        "name differs", "folder path differs", "lies in another folder there", "moved, now named")),
     "A copy has another name or lies in another folder",
     "Somebody renamed or moved it, or a folder above it, in the new Workspace; or the old one was renamed or moved since "
     "the last catch-up, which follows that.",
     "None automatic: a name and a place somebody chose in the new Workspace stay.", False),
    # Taken from s.sarafgloabalexim.com -> t. (2026-11-01): findings the check reported as
    # "unclassified" until each was traced to its cause.
    ("gmail.link_scan_fixed", "gmail", lambda t: "Pre-delivery link scan: HTTP 404" in t
                                                or "Multipart body has no readable parts" in t,
     "Link mail held back by a link check that has since been fixed",
     "Split mail scans each email for Drive links before delivery. Until 2026-10-31 a link to "
     "a file nobody can read (404) blocked the email, and until 2026-11-01 so did a bounce "
     "report with no text part. Both now deliver (an unreadable link is left as found; the "
     "bounce is read raw), but the emails already held stayed FAILED_SPLIT.",
     "The missing-mail repair delivers them through the engine with links rewritten "
     "(repair.repair_verified_missing_mail now takes these two errors).", True),
    ("gmail.link_owner_not_migrated", "gmail", lambda t: "Unresolved Drive link mapping" in t,
     "Link mail waiting for the linked file's owner",
     "The email links to a file owned by someone on the source who is not migrated yet, so "
     "there is no target copy to point the link at. Delivering it now would leave a link into "
     "the source tenant, which breaks when the source is shut down.",
     "Delivered by the next run once that owner's Drive is migrated (ordered passes: Drive for "
     "every user before mail). In a run of chosen users it waits for the owner's run.", False),
    ("gmail.link_scan_encrypted", "gmail", lambda t: "Encrypted MIME content cannot be cla" in t,
     "Encrypted mail cannot be scanned for links",
     "An S/MIME or PGP body cannot be read, so whether it carries a Drive link is unknown.",
     "None automatic: a person decides whether to send it through Google's import as it is.", False),
    ("gmail.duplicate", "gmail", lambda t: '"messageId"' in t and '"target"' in t and '"source"' not in t,
     "An email is on the target twice",
     "In split mode the engine writes the link mail with its links rewritten, and Google's "
     "import, run after, can bring the same email again with the original links (19 on "
     "finance@s., 2026-11-01). The import's copy still points at the source.",
     "Automatic (operator, 16 Nov 2026: keep the better copy): the DMS check keeps the mapped copy with its "
     "links rewritten and trashes the import's copy -- only when it is byte for byte the unrewritten source "
     "(split_mail.trash_dms_duplicate; recoverable 30 days, DMS_TRASH_DUPLICATES=0 turns it off). Any other "
     "second copy is left and listed. A pair in the Trash on both tenants (the source email trashed, imported "
     "twice -- Gmail does not de-duplicate a re-import in Spam or Trash) is deleted permanently by the repair after "
     "each Gmail check when the copy is the unrewritten source and the kept one is verified (operator, 9 Dec 2026; "
     "trash_duplicates.py; DMS_PURGE_TRASH_DUPLICATES=0 turns it off).", True),
    ("gmail.rate_limited", "gmail", lambda t: "HTTP 429" in t or "rateLimitExceeded" in t,
     "Gmail refused a read during the check",
     "Gmail's per-user limit: a check reading the same mailbox as a running migration or "
     "another check runs it dry.",
     "Nothing on either tenant is wrong: the repair policy's next check reads it again.", True),
    ("drive.comments_unreadable", "drive", lambda t: "Comment threads: HTTP 404" in t or "Comment threads: HTTP 403" in t,
     "Comments on a file could not be read",
     "A Form or Site has no Drive comments and answers 404; a file the reader cannot open "
     "answers 403 or 404.",
     "Forms are compared by their body instead (since 2026-11-01). Anything else is listed "
     "for a person.", False),
    ("drive.missing_on_target", "drive", lambda t: any(w in t for w in (
        "not on the target", "in the target's trash", "absent from destination inventory")),
     "A copied file is gone from the target",
     "The ledger maps it, but the target copy was deleted or binned after the run (a reset or a "
     "person), or the target account itself was replaced.",
     "A repair of the person's Drive forgets the mapping of what it confirms gone and copies it again, a folder with all that "
     "lay in it, in a shared drive too, and the shortcuts to it (finding_repairs.recopy_missing_drive, lesson 267); it never "
     "starts for this alone, since a person may have deleted it.", False),
    ("contacts.unmapped_source", "contacts", lambda t: "have no ledger mapping" in t,
     "A source contact has no copy",
     "Added at the source after the run, or the run stopped before it.",
     "Repair runs the contacts pass again (finding_repairs.recopy_gone_items): the new contact is copied and any "
     "earlier copy adopted by its marker; the delta (Mirror) copies it too.", True),
    ("contacts.missing_on_target", "contacts", lambda t: "not on the target" in t,
     "A copied contact is gone from the target",
     "Deleted on the target after the run.",
     "Repair copies it again (finding_repairs.recopy_gone_items: the engine confirms the 404 first) and rechecks.", True),
    ("contacts.differs", "contacts", lambda t: '"diffs"' in t,
     "A contact, its labels or its star differ",
     "Changed on either side since the run, or one of the fields that were not migrated before lesson 266 (anniversaries, "
     "chat names and more).",
     "Repair runs the contacts pass again over what the check names (finding_repairs.recopy_gone_items); not by itself in "
     "an account somebody already works in.", True),
    ("chat.not_migrated", "chat", lambda t: "Source Chat space has no migration mapping" in t
                                           or "chat could not be verified" in t,
     "Chat was not migrated",
     "Chat is off by default since 2026-10-31 (MIGRATE_CHAT); a check of an earlier run still "
     "lists its spaces as owed.",
     "Turn Chat on for a run that should carry it; otherwise nothing is owed.", False),
    ("tasks.list_missing", "tasks", lambda t: "Task list not found" in t,
     "A task list is gone from the target",
     "Deleted on the target after the run (a reset, or the account was replaced).",
     "Repair copies the list and its tasks again (finding_repairs.recopy_gone_items) and rechecks.", True),
    ("tasks.missing_on_target", "tasks", lambda t: "not on the target" in t,
     "A to-do is gone from the new account",
     "Deleted there after the run.",
     "Repair copies it again (finding_repairs.recopy_gone_items); not by itself in an account somebody already works in.", True),
    ("tasks.differs", "tasks", lambda t: '"diffs"' in t,
     "A to-do, its list or its place in it differs",
     "Changed on either side since the run, or a list migrated before its order was (lessons 236, 265).",
     "Repair brings it in step (finding_repairs.repair_tasks, .recopy_gone_items); not by itself in an account somebody "
     "already works in.", True),
]
BY_ID = {i[0]: i for i in ISSUES}


def classify(service: str, item) -> str:
    """The kind of one finding, from its own words; 'unclassified' when none fits."""
    # A notCopied finding can carry a migration audit failure verbatim. Its
    # `type` is the audit item type (`message`, `draft`, ...), not the service
    # name, so it must enter the run-failure classifier directly instead of
    # falling through to the legacy service-name comparison below.
    if isinstance(item, dict) and isinstance(item.get("notCopied"), dict):
        failure = item["notCopied"]
        if failure.get("type") and failure.get("error"):
            kind = classify_failure(str(failure["type"]), str(failure["error"]))
            if kind != "unclassified":
                return kind
    text = json.dumps(item, default=str) if not isinstance(item, str) else item
    for issue_id, svc, matches, *_ in ISSUES:
        if svc == service and matches(text):
            return issue_id
    # A run kind filed under the whole service ("drive") is a 1:1 finding too: "mapped parent folder IDs
    # differ" was queued as unclassified and never reached its entry (found writing the P2.6 scenarios).
    for kind, types, matches, *_ in RUN_KINDS:
        if types == service and matches(text):
            return kind
    return "unclassified"


# Bump when classification rules change. Unknown is a result, not an instruction
# to rescan every historical finding for every newly checked message.
CLASSIFIER_VERSION = 9       # 9: drive.edit_not_carried (lesson 330)
                             # 8: run.service_off (lesson 316)
                             # 7: run.shared_drive_deleted, run.shared_drive_no_way_in (lesson 248)
                             # 6: calendar.event_differs (lesson 244)
                             # 5: a Sheet's "cell content/style differs" is drive.native_structure (lesson 149)
CLASSIFY_BATCH = 5000


def ensure(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS issue_fix_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, fixed_at TEXT NOT NULL, source_user TEXT NOT NULL,
        service TEXT NOT NULL, issue TEXT NOT NULL, item_id TEXT, how TEXT NOT NULL)""")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(verification_repair_queue)")}
    if not cols:
        return
    if "issue" not in cols:
        conn.execute("ALTER TABLE verification_repair_queue ADD COLUMN issue TEXT")
    if "issue_version" not in cols:
        conn.execute("ALTER TABLE verification_repair_queue ADD COLUMN issue_version INTEGER NOT NULL DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_finding_issue_version ON verification_repair_queue(issue_version)")
    rows = conn.execute(
        "SELECT rowid, service, category, detail FROM verification_repair_queue "
        "WHERE issue_version < ? ORDER BY issue_version, rowid LIMIT ?",
        (CLASSIFIER_VERSION, CLASSIFY_BATCH)).fetchall()
    for r in rows:
        try:
            item = json.loads(r[3])
        except ValueError:
            item = r[3]
        conn.execute("UPDATE verification_repair_queue SET issue=?,issue_version=? WHERE rowid=?",
                     (classify(r[1], item if r[2] != "notCopied" else {"notCopied": item}),
                      CLASSIFIER_VERSION, r[0]))


def log_resolved(conn, rows, now: str) -> None:
    """One line per finding a fresh check no longer finds: how its kind is fixed."""
    for r in rows:
        issue = r["issue"] or "unclassified"
        spec = BY_ID.get(issue) or RUN_BY_ID.get(issue)
        how = spec[5] if spec else "No longer found by a fresh, complete check."
        conn.execute("INSERT INTO issue_fix_log(fixed_at,source_user,service,issue,item_id,how) "
                     "VALUES(?,?,?,?,?,?)", (now, r["source_user"], r["service"], issue, r["item_id"], how))


def summary_empty() -> list[dict]:
    return [{"id": i, "service": svc, "title": title, "cause": cause, "fix": fix, "auto": auto,
             "open": 0, "fixed": 0, "lastFixed": None} for i, svc, _m, title, cause, fix, auto in ISSUES]


def _open_rows(conn) -> list[tuple[str, str, str]]:
    """(kind, category, source_user) for every open finding. A ledger whose queue
    predates kinds (the column is added on the next write) is classified here, from
    each row's stored detail, rather than read as having nothing open."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "verification_repair_queue" not in tables:
        return []
    cols = {r[1] for r in conn.execute("PRAGMA table_info(verification_repair_queue)")}
    pick = "issue" if "issue" in cols else "NULL"
    out = []
    for issue, service, category, detail, user in conn.execute(
            f"SELECT {pick}, service, category, detail, source_user FROM verification_repair_queue "
        "WHERE state NOT IN ('RESOLVED','OUT_OF_SCOPE')"):
        if not issue or issue == "unclassified":
            try:
                item = json.loads(detail)
            except ValueError:
                item = detail
            issue = classify(service, item if category != "notCopied" else {"notCopied": item})
        out.append((issue, category, user))
    return out


def user_reason(conn, source_user: str, limit: int = 4) -> str:
    """One user's open findings by kind, most first -- what a failed acceptance says
    instead of "Selected scope has unresolved ... findings" (live, 6 dharan users read
    only that; their findings were Doc/Slide rebuilds and files not copied yet)."""
    counts: dict[str, int] = {}
    for issue, _category, user in _open_rows(conn):
        if user == source_user:
            counts[issue] = counts.get(issue, 0) + 1
    if not counts:
        return ""
    parts = [f"{n} {(BY_ID.get(k) or RUN_BY_ID.get(k))[3] if (BY_ID.get(k) or RUN_BY_ID.get(k)) else 'not a known kind yet'}"
             for k, n in sorted(counts.items(), key=lambda kv: -kv[1])[:limit]]
    more = len(counts) - limit
    return "; ".join(parts) + (f"; and {more} more kind(s)" if more > 0 else "")


def summary(conn) -> dict:
    """Every known kind with its counts (open now, by category; fixed so far; last
    fixed), plus the latest fixes -- for the One-to-one page and the pair card."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    open_, by_cat, fixed, last, recent = {}, {}, {}, {}, []
    for issue, category, _user in _open_rows(conn):
        open_[issue] = open_.get(issue, 0) + 1
        by_cat.setdefault(issue, {})[category] = by_cat.setdefault(issue, {}).get(category, 0) + 1
    if "issue_fix_log" in tables:
        for issue, n, at in conn.execute("SELECT issue, COUNT(*), MAX(fixed_at) FROM issue_fix_log GROUP BY 1"):
            fixed[issue], last[issue] = n, at
        recent = [dict(zip(("fixedAt", "user", "service", "issue", "item"), r)) for r in conn.execute(
            "SELECT fixed_at,source_user,service,issue,item_id FROM issue_fix_log ORDER BY id DESC LIMIT 50")]
    kinds = [{"id": i, "service": svc, "title": title, "cause": cause, "fix": fix, "auto": auto,
              "open": open_.get(i, 0), "openByCategory": by_cat.get(i, {}),
              "fixed": fixed.get(i, 0), "lastFixed": last.get(i)}
             for i, svc, _m, title, cause, fix, auto in ISSUES]
    issue_ids = {row[0] for row in ISSUES}
    for kind, spec in RUN_BY_ID.items():
        if kind in issue_ids or not (open_.get(kind) or fixed.get(kind)):
            continue
        kinds.append({"id": kind, "service": kind.split(".", 1)[0], "title": spec[3],
                      "cause": spec[4], "fix": spec[5], "auto": spec[6],
                      "open": open_.get(kind, 0), "openByCategory": by_cat.get(kind, {}),
                      "fixed": fixed.get(kind, 0), "lastFixed": last.get(kind)})
    if open_.get("unclassified") or fixed.get("unclassified"):
        kinds.append({"id": "unclassified", "service": "", "title": "Not a known kind yet",
                      "cause": "", "fix": "Read the finding; add its kind here once understood.", "auto": False,
                      "open": open_.get("unclassified", 0), "openByCategory": by_cat.get("unclassified", {}),
                      "fixed": fixed.get("unclassified", 0),
                      "lastFixed": last.get("unclassified")})
    return {"kinds": kinds, "recent": recent}


def users_for(conn, issue: str) -> list[dict]:
    """Who one kind affects: open findings per user, and fixes recorded for them."""
    per: dict[str, dict] = {}
    for kind, _cat, user in _open_rows(conn):
        if kind == issue:
            per.setdefault(user, {"user": user, "open": 0, "fixed": 0, "lastFixed": None})["open"] += 1
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='issue_fix_log'").fetchone():
        for user, n, at in conn.execute("SELECT source_user, COUNT(*), MAX(fixed_at) FROM issue_fix_log "
                                        "WHERE issue=? GROUP BY 1", (issue,)):
            row = per.setdefault(user, {"user": user, "open": 0, "fixed": 0, "lastFixed": None})
            row["fixed"], row["lastFixed"] = n, at
    return sorted(per.values(), key=lambda r: (-(r["open"] + r["fixed"]), r["user"]))


# ---------------------------------------------------------------------------
# Run failures: what a migration itself could not do (FAILED rows in audit_log), named the
# same way the one-to-one findings above are. Each run that finds a new cause adds one here,
# with a fix -- automatic where it can be -- so the next run handles it on its own. Taken
# from dharan.gov.np -> s. (2026-10-25), where all 194 failures read "not yet classified".
# id, item types (None = any), matches(error text), title, cause, fix, auto
RUN_KINDS = [
    ("run.signin_withdrawn", None,
     lambda t: "invalid_grant" in t and ("expired or revoked" in t.lower() or "token has been" in t.lower()),
     "The person's own sign-in was withdrawn or expired",
     "A migration without admin rights acts through each person's own sign-in. Google ends it when they remove "
     "Bitport's access in their Google account, when they change their password (it ends mail access), or after 7 days "
     "if the sign-in app is still in Testing (rclone's experience: publish it). Every call for that person then fails.",
     "Send the person their sign-in link again; once they allow it, the next catch-up goes on with them by itself. Nothing was "
     "written with the old sign-in after it ended.", False),
    ("run.dns", None,
     lambda t: "Unable to find the server" in t or "Name or service not known" in t
     or "Temporary failure in name resolution" in t,
     "The server could not look up Google's address for a moment",
     "A DNS lookup failed on this server's Wi-Fi for longer than one call's retries (P3.7 run 11, a. -> b., "
     "22 Nov 2026: one link repoint, 'Unable to find the server at docs.googleapis.com').",
     "Nothing was written. Repair re-runs a FAILED link repoint (repair.pending_share_users) and re-copies a "
     "FAILED file (repair.retry_drive_stragglers).", True),
    ("run.backend_500", ("file", "folder", "shortcut"),
     lambda t: "exhausted" in t and "HTTP 500" in t and "internalError" in t,
     "Google's backend failed an upload repeatedly",
     "Drive answered 500 internalError to every try of one upload (P3.7 run 7, a. -> b., 21 Nov 2026: two "
     "files); nothing was created.",
     "The end-of-run repair copies the file again (repair.retry_drive_stragglers); run 7 ended with 0 "
     "failed items.", True),
    ("run.google_unavailable", None,
     lambda t: "exhausted" in t and any(f"HTTP {c}" in t for c in (500, 502, 503, 504)),
     "A Google API stayed unavailable through every retry",
     "Google answered 5xx (UNAVAILABLE, backend error) to every try of one call (P3.7 run 13, a. -> b., 22 Nov "
     "2026: one Sheet's link check, Sheets API 503 six times); nothing was written.",
     "Repair re-runs what failed: a link repoint (repair.pending_share_users), a file "
     "(repair.retry_drive_stragglers).", True),
    ("run.shared_drive_5xx", ("shared_drive",),
     lambda t: any(f"HttpError {c} " in t for c in (500, 502, 503, 504)),
     "Google failed a shared drive lookup for a moment",
     "Drive answered 500 Internal Error to the target lookup of one shared drive by name (a. -> b., 7 Dec 2026: "
     "SEEDED-SD-4, during the final run); nothing was created.",
     "The next whole-tenant run's shared-drive step looks it up again, and repair re-creates a FAILED, unmapped "
     "shared drive.", True),
    ("run.shared_drive_deleted", ("shared_drive",), lambda t: "was deleted in the new Workspace" in t,
     "A migrated shared drive was deleted in the new Workspace",
     "Somebody there deleted it. A catch-up leaves it so; a full run was asked to migrate into it.",
     "None by itself: whether it should come back is the client's to say.", False),
    ("run.shared_drive_no_way_in", ("shared_drive",), lambda t: "Bitport migrates into it as that account" in t,
     "Bitport's own account was taken out of a shared drive in the new Workspace",
     "Bitport puts files into a shared drive as the new Workspace's administrator, who is no member of it any more.",
     "None by itself: Bitport does not let itself back in where somebody took it out (shared_drives._sync_members). As a "
     "manager there again, the next run goes on where the last one stopped.", False),
    ("run.coverage_incomplete", ("drive", "gmail", "calendar", "contacts", "tasks"),
     lambda t: "ID coverage is incomplete" in t,
     "A user's pass ended with its coverage check incomplete",
     "The pass finished but its own source/target id check could not account for every item yet "
     "(main.migrate_user records the service FAILED so no later pass promotes the user past it).",
     "Its findings go to the repair queue; a clean re-run of the service clears the row (P3.7 run 7: "
     "cleared on its own).", True),
    ("run.resource_key", ("file", "shortcut", "acl", "comment"),
     lambda t: "File not found" in t,
     "Source file read 'not found' (resource key)",
     "An older file shared by link, reached through a shared folder, opens by id only with its "
     "resource key; without it Google answers 404.",
     "Keys are read from listings, kept in the ledger and sent on every read (resource_keys.py); "
     "repair re-walks the file and re-reads its shares and comments.", True),
    ("run.disk_full", None,
     lambda t: "No space left on device" in t or "disk is full" in t,
     "This server's disk was full",
     "Download-and-upload stages each file on the server; failed downloads left their files "
     "behind until the disk filled.",
     "Files of 256 MB and over are streamed straight into the upload, never staged "
     "(drive_engine.STREAM_ABOVE_BYTES); failed downloads remove their file; scratch is swept "
     "every 15 minutes (housekeeping.py); repair re-walks what failed.", True),
    ("run.db_rollback", None,
     lambda t: "cannot rollback - no transaction is active" in t,
     "A ledger write failed (seen as a rollback error)",
     "A full disk failed the write; the rollback after it raised and hid the real error.",
     "The real error is kept now (db.write); repair re-walks what failed.", True),
    ("run.malware_flag", ("file",),
     lambda t: "cannotDownloadAbusiveFile" in t,
     "Google flagged the file as malware or spam",
     "Google refuses to let it be downloaded, even with the acknowledgement flag.",
     "None by download: only a server-side copy carries it (pending the copy safety test).", False),
    ("run.form_rebuild", ("file",),
     lambda t: "forms.googleapis.com" in t and "INVALID_ARGUMENT" in t,
     "A Form could not be rebuilt",
     "An image's address is the source's own, which the target's Forms service cannot fetch "
     "('Failed to fetch image from source_uri'); the batch is all-or-nothing, so nothing landed.",
     "The rebuild retries without the images it cannot fetch and names them as left out "
     "(native_api._without_images); the next run rebuilds the Form.", True),
    ("run.comment_missing", ("comment",),
     lambda t: "Mapped comment/reply is missing" in t,
     "A copied comment is missing on the target",
     "Comment ids are unique within one file only: two copies of one Doc shared an id, and the "
     "second file found the first file's mapping.",
     "Comment mappings are keyed by file (migration_comments.reconcile); the next run copies "
     "the second file's comment.", True),
    ("run.comment_differs", ("comment",),
     lambda t: "Existing target comment/reply differs" in t,
     "A copied comment reply is reported as different, but nothing differs",
     "Drive drops the trailing space the engine writes after an action-only reply's "
     "\"[Author, date]\" prefix, so an exact comparison refused the reply as changed.",
     "Comparison ignores trailing whitespace (migration_comments._text), fixed 2026-11-04; the "
     "next run stops reporting it. Real text edits on the target are still preserved, not overwritten.", True),
    ("drive.parent_folder", "drive", lambda t: "mapped parent folder IDs differ" in t,
     "A file sits in a duplicate of its folder",
     "The target already had two folders with the same name and creation time (16 Dec 2025, before "
     "this migration). The ledger maps the first; some files sit in the second.",
     "Automatic (repair_parent_folders): a file in a same-name duplicate is moved to the mapped folder "
     "and read back; one that lies in a folder with another name was moved by somebody (drive.name_or_place).", True),
    ("drive.forms_response_sheet", "drive", lambda t: "native Sheet entered values, formatting, or structures differ" in t,
     "A Form's responses Sheet differs from the source",
     "A responses Sheet is filled by its Form. Google offers no way to copy a Form's past responses "
     "into the new Sheet or to link them (the Form's linkedSheetId is read-only), so the copy's rows "
     "and structure differ from the source's. Seen on 6 Sheets across 5 users (account 3, 6 Nov 2026).",
     "DOCUMENTED EXCEPTION, not repaired. The Sheet and its Form are copied, owned and shared as in the "
     "source, so the people who use them keep access; only the response rows differ. A repair keeps a "
     "backup of the target copy. Relinking the Form to its Sheet is done by hand (form_relink.py).", False),
    ("drive.sheet_too_large", "drive", lambda t: "allocated cells exceed the explicit per-read budget" in t,
     "A Sheet is too large to compare cell by cell",
     "The check reads a Sheet's grid in bounded requests and refuses one whose ALLOCATED cells (rows x "
     "columns, blank included) exceed 2,000,000 -- reading it would take thousands of requests (seen on "
     "suchanaadhikari@, account 3).",
     "None automatic. Raise VERIFY_SHEET_CELL_BUDGET for a Sheet the operator has qualified; until then "
     "the Sheet reads UNVERIFIED, never identical.", False),
    ("run.api_disabled", None,
     lambda t: "has not been used in project" in t and "disabled" in t,
     "An API is switched off in the key's Cloud project",
     "The key's project never enabled the API a pass uses (Keep on the target project, 29 Nov 2026).",
     "Enable it in that project (ensure_apis.py lists every API setup enables, and enables them); the next run "
     "copies what was missed. Not automatic: enabling an API needs the project owner.", False),
    ("run.copy_blocked", None,
     lambda t: "cannotCopyFile" in t or "cannot be copied by the user" in t,
     "Its owner has turned copying off",
     "An outsider's file with 'viewers can't download, print or copy' set: Google refuses a copy, and with no "
     "download there is no other route (5 such files at yipl.com.np, a similar tool, Dec 2026).",
     "Before the old account goes: the user opens it from the old account and downloads it if allowed, or asks the "
     "owner to share it with the new address. Listed in the client report. Not automatic: only the owner can "
     "allow a copy.", False),
    ("run.service_off", None,
     lambda t: "Active session is invalid" in t or "Mail service not enabled" in t
     or "404 when requesting https://tasks.googleapis.com/tasks/v1/users/@me/lists?" in t,      # verification_reads.NO_TASKS
     "An account had no Drive, no mailbox or no to-do lists while this was read",
     "Google's words for an account without a licence, or with the service switched off for it. It happens in the middle of a "
     "run when a subscription ends or somebody takes the licence away.",
     "Bitport leaves the service out and says so (people_left); once the account has it again the next run reads it whole, and "
     "repair asks again for the comments and shares that were refused (retry_unreadable_reads).", True),
    ("run.not_calendar_user", None,
     lambda t: "notACalendarUser" in t or "must be signed up for Google Calendar" in t,
     "The account cannot use Google Calendar",
     "Calendar refuses an account that is suspended or has no Calendar licence (F-suspend, VM, 29 Nov 2026: the "
     "twin suspended on b. mid-run; s./t. lost Calendar with their subscription, 16 Nov 2026).",
     "Unsuspend the account or give it a licence with Calendar; the next run copies its calendar. Not automatic: "
     "an account's status and licence are the admin's.", False),
    ("run.reply_lost", None,
     lambda t: ("reply lost" in t or "Connection reset by peer" in t or "Connection aborted" in t
                or "Remote end closed connection" in t or "RemoteDisconnected" in t),
     "A write's reply never came back, so it may have landed",
     "The connection dropped after Google received a write (failpoint ':lost' in the campaign; live, a reset "
     "socket). Repeating it blindly could make a second copy.",
     "Never repeated blindly: a copy is adopted if it landed (drive_engine._take_placed), a comment's earlier "
     "attempt is reconciled first (run.comment_prior_attempt), everything else is retried by repair.", True),
    ("run.comment_prior_attempt", ("comment",),
     lambda t: "Prior uncertain comment/reply delivery needs reconciliation" in t,
     "A comment was not copied because an earlier attempt is on record",
     "A comment's create call that never answered is not repeated blindly. The record of that attempt was "
     "kept when its Doc was copied again to a new target file, so the old copy's record blocked the new "
     "copy's comments (finance@ and it.department@, account 3, 7 Nov 2026).",
     "Fixed 2026-11-08: only an attempt against the same target file blocks (migration_comments.reconcile); "
     "the next run copies the comments to the new file. On the SAME file the comment is looked for again: what is not "
     "there ten minutes later was never written, and the next check's repair writes it. What was there and is gone was "
     "taken out by somebody in the new Workspace, and stays so.", True),
    ("run.mail_owed_to_dms", ("message", "draft"),
     lambda t: any(m in t for m in ("Ambiguous destination Message-ID", "Unresolved Drive link mapping")),
     "Link mail left to Google's DMS",
     "The engine cannot deliver it rewritten: the target already holds the Message-ID more than once, or a link "
     "names a file with no copy on the target (9 on audit@, account 3, 8 Nov 2026).",
     "The operator's choice (8 Nov 2026): the DMS carries it with the rest, its links unrewritten. Owed, never a "
     "blocker of the DMS (config.DMS_OWED_FAILURES).", True),
    ("drive.daily_cap", ("file", "folder"),
     lambda t: "userRateLimitExceeded" in t and ("copy" in t or "exhausted" in t),
     "Google's daily copy allowance was spent",
     "Google lets a tenant copy about 750 GB in 24 hours and refuses the rest with 403 userRateLimitExceeded; each "
     "copy's share comes back 24 hours after it was made (a. -> b., 4 Dec 2026: 87 files in one capped batch).",
     "Owed, not lost: the next run after the allowance returns copies it (the batch driver waits for it). Nothing to "
     "do by hand.", True),
    ("run.stopped_mid_wait", None,
     lambda t: "stopped while waiting out a Google rate limit" in t,
     "Stopped while it waited out a rate limit",
     "A Stop (the operator's, or the batch driver's when copies hit the daily cap) arrived while the item was waiting "
     "out Google's pushback (a. -> b., 4 Dec 2026: 179 files when batch-2 was stopped at the cap).",
     "Nothing was written for it; the next run copies it.", True),
    ("run.rate_limited", None,
     lambda t: "exhausted" in t and ("HTTP 429" in t or "RESOURCE_EXHAUSTED" in t),
     "Google kept saying 'slow down' longer than the retries waited",
     "A per-minute quota (Sheets reads, 60 a minute per user) spent by many users finishing a pass at the same moment; "
     "a 429 RESOURCE_EXHAUSTED got the standard six tries, about a minute (P3.5 run 2, 20 Nov 2026: three link rewrites).",
     "Fixed 2026-11-20: every 429 gets the rate-limit budget (resilience.RATE_LIMIT_RETRY_BUDGET, about three minutes); a "
     "link rewrite still lost is repointed by the verify's repair (repair_verified_native_links).", True),
    ("gmail.dms_copy_unrewritten", ("message",),
     lambda t: "DMS copy awaits its link rewrite" in t,
     "A DMS copy's rewritten email did not read back the same",
     "The split mail pass found the DMS's copy of a link email (the source email, links unrewritten), inserted the "
     "rewritten one and read it back, and the read-back differed; both copies were kept (a. -> b., 7 Dec 2026: the "
     "pass now replaces such copies itself, 9,234 of them were the reason 280 users read FAILED).",
     "Needs a person: compare the two copies on the target, keep the rewritten one, delete the other.", False),
    ("gmail.reset_leftover", ("message", "draft"),
     lambda t: "Existing destination Message-ID has different content" in t,
     "The target already holds this Message-ID with other content",
     "The destination has the same Message-ID but its content does not prove it is the expected copy. The existing "
     "message may be a live user edit or an unrelated collision, not a reset leftover.",
     "Needs a person: compare the source and destination raw messages, decide which copy should remain, and reconcile "
     "the mapping before retrying. Automatic retry is intentionally blocked for this conflict.", False),
    ("gmail.source_gone", ("message",),
     lambda t: "Gmail raw read" in t and "HTTP 404" in t and ("notFound" in t or "Not Found" in t),
     "The source message disappeared after it was listed",
     "Gmail listed a message that was deleted before the raw read.",
     "Record the item as SOURCE_GONE. There is no source content left to migrate and it is not a run failure.", True),
    ("gmail.destination_ambiguous", ("message", "draft"),
     lambda t: "Ambiguous unclaimed destination Message-ID" in t,
     "More than one destination message could match",
     "Several unclaimed destination messages share the Message-ID, so Bitport cannot identify the right copy safely.",
     "Needs a person: inspect the target messages with this Message-ID, identify the intended copy, and resolve the "
     "duplicate or mapping before retrying. Bitport never chooses one by order.", False),
    ("run.held_for_drive", None,
     lambda t: "held: this user's Drive did not migrate" in t,
     "Mail or calendar held back for Drive",
     "Their links would keep pointing at the source while the user's Drive is unfinished.",
     "Runs on its own once the user's Drive succeeds (the next run).", True),
    ("run.outsider_share_refused", ("outsider_access",),
     lambda t: '"grantee"' in t,
     "An outsider's share could not reach the new account",
     "Someone outside the old Workspace (another organisation's shared drive, or a personal account) shared it with "
     "the person, and Google refused Bitport giving the new address the same access (403, 404 or 400: only its owner, "
     "or that organisation's sharing settings, can allow it). infinexcreation.com, 26 Dec 2026, incident 961: until "
     "lesson 114 Bitport's own staging drive also read as an outsider's, and its copies in transit failed here.",
     "Listed for the person in the client report: ask the owner to share it with the new address, or open it from "
     "the old account and keep a copy before that account goes. Not automatic: only the owner can share it.", False),
]
RUN_BY_ID = {k[0]: k for k in RUN_KINDS}


def classify_failure(item_type: str, text: str) -> str:
    for kind, types, matches, *_ in RUN_KINDS:
        if (types is None or item_type in types) and matches(text or ""):
            return kind
    return "unclassified"


def run_failure_summary(conn) -> dict:
    """Run failures by kind: open (audit_log still FAILED) and fixed (item_retries: a FAILED
    row later replaced by anything else, and still not failed). Corpus-scoped like
    repair.survey."""
    scope = ("(NOT EXISTS (SELECT 1 FROM identity_map) OR EXISTS (SELECT 1 FROM identity_map m "
             "WHERE m.source_email={t}.source_user))")
    kinds = {k[0]: {"id": k[0], "title": k[3], "cause": k[4], "fix": k[5], "auto": k[6],
                    "open": 0, "fixed": 0} for k in RUN_KINDS}
    kinds["unclassified"] = {"id": "unclassified", "title": "Not a known kind yet", "cause": "",
                             "fix": "Read, named and given a fix after this run.", "auto": False,
                             "open": 0, "fixed": 0}
    for item_type, text in conn.execute(
            "SELECT a.item_type, a.error_message FROM audit_log a WHERE a.status='FAILED' AND "
            + scope.format(t="a")).fetchall():
        kinds[classify_failure(item_type, text or "")]["open"] += 1
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "item_retries" in tables:
        for item_type, text in conn.execute(
                "SELECT r.item_type, r.prev_error FROM item_retries r WHERE r.id=(SELECT MAX(id) "
                "FROM item_retries x WHERE x.source_user=r.source_user AND x.item_id=r.item_id "
                "AND x.item_type=r.item_type) AND r.new_status!='FAILED' AND NOT EXISTS (SELECT 1 "
                "FROM audit_log a WHERE a.source_user=r.source_user AND a.item_id=r.item_id AND "
                "a.item_type=r.item_type AND a.status='FAILED') AND " + scope.format(t="r")).fetchall():
            kinds[classify_failure(item_type, text or "")]["fixed"] += 1
    return {"kinds": [v for v in kinds.values() if v["open"] or v["fixed"]],
            "open": sum(v["open"] for v in kinds.values()),
            "unclassified": kinds["unclassified"]["open"]}


# What the person who has to act reads (Home, the Checks tab, the client's own words): a title and what to do, with no
# technical words. `fix` in the tables above is for whoever maintains Bitport. Every kind with auto=False has an entry.
_LEAVE = "leave it: the final report lists it"
_FINE = "press “It's fine as it is”"      # ... where the card has that button (status_view._check)
_ASK = "Ask whoever looks after Bitport"
PLAIN = {
    "gmail.old_drive_links": ("An email's link opens the old file",
        f"The link works until the old Workspace closes. {_ASK} to replace these emails before then."),
    "gmail.body_link_copy": ("An email's text differs",
        f"Open the email in the old and the new mailbox. If the new one reads the same, {_LEAVE}."),
    "gmail.link_owner_not_migrated": ("Emails wait for the owner of a linked file",
        "Migrate the person who owns the file. These emails follow with the next run."),
    "gmail.link_scan_encrypted": ("Encrypted emails are waiting",
        "Bitport cannot look inside them for links. Decide whether they may be migrated as they are."),
    "gmail.dms_copy_unrewritten": ("An email is in the new mailbox twice",
        "Compare the two, keep the right one and delete the other."),
    "gmail.reset_leftover": ("The new mailbox already has another version of an email",
        "Compare both versions in the old and the new mailbox and keep the right one."),
    "gmail.destination_ambiguous": ("An email is in the new mailbox more than once",
        "Keep one and delete the others. The next run carries on with it."),
    "gmail.draft_differs": ("A draft differs",
        "Nothing to do if the person wrote on it, sent it or deleted it. Otherwise open the old draft and add what is missing."),
    "chat.attributed": ("A Chat message carries a note of who wrote it", "Nothing to do. The message is there."),
    "chat.space_type": ("A direct chat became a group chat", "Nothing to do. Every message is there."),
    "chat.members": ("Someone is missing from a Chat conversation",
        "Add them in the new Workspace, if they should be in it."),
    "chat.sender": ("A Chat message shows another sender", "Nothing to do. The message says who wrote it."),
    "chat.text": ("A Chat message's text differs", f"Compare both messages. If the new one reads the same, {_LEAVE}."),
    "chat.not_migrated": ("Chat was not migrated",
        "If the client wants it, turn Chat on for the next run. Otherwise there is nothing to do."),
    "calendar.cancelled_on_source": ("An event cancelled in the old calendar is still in the new one",
        "Delete it in the new calendar, if it really is cancelled."),
    "calendar.extra_grant": ("Someone can open a calendar who could not before",
        "Ask its owner. If it should not be so, they take the access away in the calendar's settings."),
    "drive.edit_not_carried": ("A file was changed in the old account after it was migrated",
        "Bitport kept the new one as it is, because somebody changed it there too or because Google offers no way to bring this "
        f"change over. Open both. If something is missing in the new one, add it there. Then {_LEAVE}."),
    "drive.external_copy_review": ("Check who can open a file that came from outside",
        "The person has their own version of a file that belongs to someone else. Decide who should keep access to it."),
    "drive.form_relinked": ("A form's answer sheet has one tab more", "Nothing to do. New answers go to that tab."),
    "drive.script_project": ("A script project differs",
        "Someone who knows the script compares both versions and adds what is missing to the new one."),
    "drive.sheet_tabs": ("A spreadsheet's tabs differ",
        "Compare the tabs and add what is missing to the new file. Do not delete a tab: links may point to it."),
    "drive.content_changed": ("A file's content differs",
        f"Open both files. If the new one is fine, {_LEAVE}. If it is wrong, {_ASK[0].lower()}{_ASK[1:]} to migrate it again."),
    "drive.group_grant": ("A file is not shared with a group yet",
        "Create the group in the new Workspace, or share the file with its people."),
    "drive.ab_test_residue": ("A file is shared with an old test account", "Nothing to do. It is left over from a test."),
    "drive.comments": ("A file's comments differ",
        f"Compare the comments in both files. If nothing that matters is missing, {_LEAVE}."),
    "drive.comment_quote_escaped": ("A comment's quoted text looks odd", "Nothing to do. The comment itself is right."),
    "drive.comments_unreadable": ("A file's comments could not be read", "Open both files and compare their comments."),
    "drive.shared_drive_unread": ("A shared drive could not be compared",
        "Nobody Bitport can work with is in it any more. Let one of its people back in and check again, or open it in both "
        "Workspaces and compare what is in it."),
    "drive.grant_extra": ("Someone can open a file or a shared drive who could not before",
        "Ask its owner, or a manager of the shared drive. If it should not be so, they take the access away there."),
    "drive.name_or_place": ("A file or folder has another name or place",
        "Nothing to do if somebody changed it in the new account. Otherwise give it the name and the folder it has in the old one."),
    "drive.missing_on_target": ("A migrated file is gone from the new account",
        f"Someone deleted it there. If it should come back, {_ASK[0].lower()}{_ASK[1:]}. If not, {_LEAVE}."),
    "drive.forms_response_sheet": ("A form's answers differ",
        f"Compare the answers in both spreadsheets. If the new one has them all, {_LEAVE}."),
    "drive.sheet_too_large": ("A spreadsheet is too big to compare",
        f"Open both and look them over. If the new one is fine, {_LEAVE}."),
    "run.signin_withdrawn": ("A person took back their permission",
        "Send them their sign-in link again (Get started, Sign-ins). Once they allow it, the next catch-up goes on with them."),
    "run.malware_flag": ("Google blocks a file as harmful",
        "Google lets nobody migrate it. Tell its owner, who can remove it or replace it."),
    "run.api_disabled": ("A Google service is switched off for Bitport", f"{_ASK} to switch it on, then run it again."),
    "run.copy_blocked": ("A file's owner does not allow it to be migrated",
        "Ask the owner to allow it, or to share the file with the person's new address, before the old account closes."),
    "run.not_calendar_user": ("An account has no calendar",
        "In admin.google.com, switch the account on or give it a licence with Calendar. The next run migrates it."),
    "run.outsider_share_refused": ("Someone outside has to share a file again",
        "Ask the file's owner to share it with the person's new address."),
    "run.shared_drive_deleted": ("A shared drive was deleted in the new Workspace",
        f"If it should come back, the new Workspace's administrator can restore it. If not, {_LEAVE}."),
    "run.shared_drive_no_way_in": ("Bitport was taken out of a shared drive",
        "In the new Workspace, make the administrator Bitport works with a manager of that shared drive again. "
        "The next run carries on with it."),
}


# What the parity gate finds itself, with no finding of a check behind it (parity_gate.assess).
GATE = {
    "shared_drive.not_copied": ("A shared drive, or a folder in one, is not migrated",
        "Nobody Bitport can work with may open it. In the old Workspace, make somebody who is migrated a manager of it, or have one "
        "of its managers sign in to Bitport if it works with everyone's own sign-in. The next catch-up migrates it."),
    "run.failed": ("Something was refused and is tried again", "Nothing to do yet. Bitport tries it again with every catch-up."),
}
_THINGS = {"drive": "Files or folders", "gmail": "Emails", "calendar": "Events", "contacts": "Contacts", "tasks": "To-dos",
           "directory": "Profile details"}
_STATES = {"missing": "are missing in the new account", "extras": "are only in the new account", "differences": "differ",
           "duplicates": "are in the new account twice", "notCopied": "are not migrated", "errors": "could not be compared"}


def for_a_person(kind: str, button: bool = False) -> tuple[str, str]:
    """(title, what to do) for a kind only a person can clear. One nothing names yet gets the general way. `button`: they can
    say there and then that it is fine as it is."""
    if button:
        title, todo = for_a_person(kind)
        return title, todo.replace(_LEAVE, _FINE) if _LEAVE in todo else f"{todo} If it may stay as it is, {_FINE}."
    if kind in PLAIN or kind in GATE:
        return PLAIN.get(kind) or GATE[kind]
    service, _, state = kind.partition(".")
    title = next((k[3] for k in [*ISSUES, *RUN_KINDS] if k[0] == kind),
                 f"{_THINGS[service]} {_STATES[state]}" if service in _THINGS and state in _STATES else "Something that has no name yet")
    return title, f"Compare the old and the new version. If the new one is fine, {_LEAVE}. If not, {_ASK[0].lower()}{_ASK[1:]}."
