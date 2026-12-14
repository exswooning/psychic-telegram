# Every run makes Bitport better

STANDING ORDER (operator, 11 Dec 2026): every run makes Bitport better. It applies to every run from now on
(migrate, delta, DMS, verify, repair, seed, setup) on every account, and it must survive any context reset.

**During every run.** Every error, stop, stall, refusal, unexpected number, or step Claude had to do by hand is an
ISSUE. Note it as it happens in `logs/lessons/<account>/<run-id>.md` (box or repo): what happened, evidence (log
line, ledger rows, incident id), cost (time, items, GB, operator minutes), and whether a person had to step in. The
live-run rule still holds: an error stops the run, it is fixed (opus allowed), the run restarts.

**After every run (before calling it done).**
1. Collect: FAILED/SKIPPED rows by kind, open incidents, repair-queue findings read "unclassified",
   operator_actions_log entries, every manual SSH/script step taken. Nothing may stay unexplained.
2. Classify each issue:
   - a. **Bug** -> root-cause fix (grep every caller; fix where they all route through) + a test that fails without it.
   - b. **Google limit** -> a `known_issues` entry (cause, fix, automatic or not), handled on its own next time.
   - c. **Missing pre-flight** -> add it to readiness / start_checks / tenant_capacity so the run refuses or warns
     BEFORE it starts.
   - d. **Manual step** -> automate it in the product (repair step, follow-on, setting, ops script under
     `scripts/ops/` with a test) -- never a one-off left in /root or /tmp.
   - e. **Operator decision** -> ask once, then record the answer as a rule (CLAUDE.md or memory).
3. Prove it: each fix has a test; each new failure kind gets a campaign scenario (`campaign.py`, groups
   errors/failures/watchers) that causes it on purpose on the sandbox and shows Bitport handling it.
4. Ship it: commit -> gate (read pytest's own rc) -> hash-checked deploy on an idle box (patch only the approved
   commit on l3novo). **A fix not deployed is not learned.**
5. Record it: one row per lesson below; CLAUDE.md only for rules that must survive a reset.

**Before every run.** Read this file and the `known_issues` for this kind of run and tenant. Pre-flight: readiness
of both sides; target storage pool vs what the run will copy, INCLUDING files shared in from outsiders (bytes per
outside owner); the daily copy cap; licences/seats; reboot pending; other jobs on the account; console logins for
the DMS for THIS pair; source protection and government status. Say in one line which past issues this run is now
protected against.

**Report.** Each run's report ends with: issues met (n), fixed + tested + deployed (n), automatic next time (n),
still open (each with its next step). Short. Times in NPT.

**Rules (binding, unchanged):** split mail; every live-run error stops, is fixed, run restarts; deploy only on an
idle box; never delete account 3's ledger; deletes sandbox-only; never notify external people; don't echo
credentials; approval/teardown is the operator's click only; commit and push finished work each turn.

## Operator decisions recorded as rules

- 11 Dec 2026: files shared INTO a user by outsiders are not copied by default. The source user gives the new
  account access (`outsider_access.py`, same role, no email); source-owned files go first; an item the user cannot
  re-share must still end up reachable from the target account (see lesson 11).

## Lessons

`scripts/lessons_brief.py` (SessionStart hook) prints every row whose Automatic or Deployed is not Y.

| # | Date | Account/run | Issue | Class | Fix commit | Test | Campaign scenario | Automatic | Deployed | Next step |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 11 Dec | 5 a.->b. DMS | Hourly DMS retry started a pipeline every hour for ~30 h (two at once): admission let a second job of one name in, release() freed the live one's slot | bug | 6c797ab | test_job_slot_reaping::TestOneJobOfANamePerAccount | - | Y | Y | Open: a watcher/incident when the same job name starts twice |
| 2 | 11 Dec | 11 designzgenius migrate | Outsiders' shared files (313 GB; 44k from one Gmail owner) copied into a 64 GB pool | missing pre-flight | 30a0159, 316a931 | test_outsider_access, test_drive_outsiders::test_access_mode_grants_what_it_can_and_copies_the_rest | - | Y | Y | Open: a pre-flight that shows shared-in bytes per outside owner vs the pool before the run (access mode now keeps the pool safe on its own) |
| 3 | 11 Dec | 11 designzgenius migrate | The shared-with-me walk ignored Stop: 550 files after SIGINT, SIGKILL needed | bug | 96472f1 | test_engines_honor_shutdown::test_the_shared_with_me_walk_stops | - | Y | Y | - |
| 4 | 11 Dec | 5 a.->b. DMS | Reconcile ran one mailbox at a time (~14 h) | bug | 46b2b83 | test_dms_reconcile_parallel | - | Y | Y | Verify workers change only with an API restart: make it per-launch |
| 5 | 11 Dec | 5 a.->b. DMS | Reconcile-trashed DMS duplicates never purged | manual step | 776688f | test_trash_duplicates | - | N | Y | Wire purge_trashed into the automatic repair, not a box loop |
| 6 | 11 Dec | 11 designzgenius setup | dwd_helper left the Client ID empty; Authorize stayed disabled; done by hand | bug | - | - | - | N | N | Keep its failure dump somewhere durable (not /tmp); fix with that evidence |
| 7 | 11 Dec | box reboot | Reboot erased /tmp (p35_dharan.sh, the adminless test copy) | manual step | - | - | - | N | N | Nothing durable in /tmp; check /tmp before any reboot |
| 8 | 11 Dec | 11 designzgenius DMS | The client's DMS could not start from the API: dwd.env holds one pair's logins | manual step | - | - | - | N | N | Per-account console logins (root-only) so the API starts any account's DMS |
| 9 | 11 Dec | 5 a.->b. verify | p197's proven link-mail holds would have blocked the verify-after-DMS gate | manual step | 44b1eda (clear_proven_split_holds) | test_repair (proven holds) | - | N | Y | Run clear_proven_split_holds automatically before that gate |
| 10 | 11 Dec | 11 designzgenius | A filter echoed a secret (BITPORT_NODE_TOKEN) into tool output | operator decision | - | - | - | N | N | Rule: never read a process environ without a deny-list; rotate that token |
| 11 | 11 Dec | 11 designzgenius | 546 outsider items the source user may only view cannot be granted (47.5k files of creative@'s, mostly sonamgears@gmail.com) | operator decision | 316a931 | test_outsider_access::test_plan_* | - | Y | Y | Access mode copies them while they fit, owes the rest (OWED_STORAGE: more storage or the owner shares); account 11's Drive pass in that mode is queued (bitport-dz-access) |
| 12 | 11 Dec | 5 a.->b. purge | 520 reconcile-trashed DMS duplicates read SPAM, not TRASH (spam the DMS imported twice), and the purge skipped them | bug | 65bcea2 | test_trash_duplicates::test_a_trashed_copy_now_in_spam_is_deleted_too | - | N | Y | What moved them from Trash to Spam is not proven; the purge loop now deletes them. Wire purge_trashed into the automatic repair (lesson 5) |
| 13 | 11 Dec | 11 designzgenius migrate | info@ Drive FAILED 'ID coverage is incomplete': two orphan folders the user owns (no parent) were never copied -- the unreached-folder sweep skipped a folder with no parent -- so their 8 files landed loose at the root (not, as first written, outsider access) | bug | (this commit) | test_drive_unreached_sweep::test_an_orphan_folder_is_copied_with_its_files_inside | - | Y | Y | Account 11's queued Drive pass copies the two folders; the parent_folder repair moves the 8 files into them |
| 14 | 11 Dec | 11 designzgenius DMS | The DMS started at the end of the mail pass held every user ("status RUNNING: its pass has not finished" -- a user leaves RUNNING only when the whole run ends) and exited rc=2; then an automatic verify held the hand-run launchers out, which did not retry | bug | - | - | - | N | N | dms_handoff: a user whose mail pass ended clean is ready even while later passes run (DMS_AT_MAIL_PASS has the same hold); launchers retry admission (done in /root/dz_after_run.py -- belongs in the product with lesson 8) |
| 15 | 11 Dec | 11 designzgenius verify | An automatic verify (repair dispatcher, 2 users' findings) ran 4 h before the client's DMS and held it out; its Drive stray check ignored Stop for 12 min (SIGKILL needed); the dispatcher started another at once, so repairs were paused (account 11, action 825) -- RESUME them after the DMS and the access pass | bug | - | - | - | N | N | Stray check reads the stop flag per item; the dispatcher does not verify a user whose mail is owed to a DMS that has not run |
| 16 | 11 Dec | 5 a.->b. DMS | The check-only DMS run exited 2 on one mailbox (info@a: 2 emails that arrived after the import), so the verify-after-DMS follow-on never started; found 3 h later | missing pre-flight | - | - | - | N | N | The pipeline runs the small-gap repair (MAIL_GAP_REPAIR_MAX) before deciding blocked; an incident when a follow-on is skipped |
| 17 | 11 Dec | operator Mac | Tailscale stopped on the operator's Mac: ~4 h with no view of the box | manual step | - | - | - | N | N | Watch from the box itself (monitor feed / WhatsApp to the operator), not only from the Mac |
| 18 | 12 Dec | 5 a.->b. parity gate | 1,247 of 1,538 differences: spam emails the DMS imported twice into the target's Spam; the findings purge only took Trash pairs | bug | (this) | test_trash_duplicates | - | Y (purge on findings) | Y | Run the findings purge before the parity gate, not by hand |
| 19 | 12 Dec | 11 designzgenius access pass | A Drive reopen (copies the clean-up removed read as lost) wiped every service from services_done; info@ read "drive" only, and was reopened on every run | bug | (this) | test_lost_mappings_rewalk | - | Y | pending | - |
| 20 | 12 Dec | 11 designzgenius | 312 link shortcuts loose at info@d.'s My Drive root | bug | (this) | test_drive_outsiders | - | Y | pending | - |
| 21 | 12 Dec | 11 designzgenius | The sender name ("Genius Designs") was not carried: only a send-as with a signature was copied | bug | (this) | test_gmail_calendar | - | Y | pending | - |
| 22 | 12 Dec | suite | The orphan-folder sweep raced its own file pool: files in flight were swept again (order-dependent test failure; would duplicate files live) | bug | (this) | test_drive_unreached_sweep | - | Y | pending | - |
| 23 | 12 Dec | 11 designzgenius (my hand run) | main.py run by hand with MIGRATION_DB set but no --account-id read the default pair and ARCHIVED account 11's ledger (put back within minutes, nothing lost) | bug | (this) | test_ledger_belongs_to_one_pair | - | Y (refused, exit 2) | pending | - |
| 24 | 12 Dec | 11 designzgenius | Lesson 23's archive ran while the API and a verify held the ledger: they kept writing the deleted WAL, new connections a new one, and the ledger was corrupted. Restored from the nightly backup (00:24Z) and redid the day's ledger lines; Google untouched | bug | (this) | test_ledger_belongs_to_one_pair | - | Y (archive refused while held) | Y | Never move a live SQLite file by hand: stop every holder first |
| 25 | 12 Dec | 11 designzgenius deep check | (a) The repair that re-walked info@'s Drive while the ledger failed (lesson 24) left 145 shortcuts beside real copies (134 not openable) and 2 duplicate files; deleted on the operator's word. (b) The outsider clean-up deleted 25 copies under a folder it removed whole but kept their mappings (verify read them missing); forgotten by hand | bug | - | - | - | N | - | remove_redundant_outsider_copies: forget every mapping under a folder it deletes whole, not only the listed items |
| 26 | 12 Dec | 5 a.->b. P5.7 Delta | 4 users FAILED on Keep: 90 reads a minute per Cloud project, shared by every worker; 9 retries were not enough | Google limit | (this) | test_keep_engine | P5.7 Delta | Y (reads paced per side, split across shards) | Y | - |
| 27 | 12 Dec | 11 designzgenius | The automatic verify ignored Stop again (60 s, then killed): its Gmail label repair does not read the stop flag (repeat of 15) | bug | - | - | - | N | - | repair_verified_gmail_labels reads shutdown_requested per message |
| 28 | 12 Dec | 5 a.->b. P5.7 check | A Delta never carried a label change on mail already migrated (27/30, same in round a2): it skips every mapped email | bug | (this) | test_gmail_calendar | P5.7 manifest | Y (history replay from the last pass's or verify's marker) | Y | - |
| 29 | 12 Dec | 5 a.->b. P5.7 check | A share removed on the source stayed on the target (5/5): a file whose last share went reads unshared and the Delta skipped its sharing | bug | (this) | test_drive_engine | P5.7 manifest | Y (migrated colleagues' grants removed; others kept) | Y | - |
| 30 | 12 Dec | 5 a.->b. P5.7 check | 8 of the 41 FAILs were the test tool's: changes later undone or deleted judged alone; edits made to cancelled events | bug (tool) | (this) | test_delta_mutate | - | Y | Y | - |
| 31 | 13 Dec | 11 designzgenius | The source guard stopped the client's verify for a person's own upload: Google logged creative@'s new .psd with no address on its upload/edit/acl/folder rows, read as "Google on Bitport's behalf" | bug | (this) | test_source_guard | - | Y (a file uploaded, or touched from a person's address, in the same read is the person's) | Y | - |
| 32 | 13 Dec | 5 a.->b. P5.7 verify | 80 of 84 "page 1 renders differently" Docs were the same page: the Delta's re-import set lines 0.24 pt higher, a third of a pixel at 80 dpi; 4 have real line-spacing loss (15 -> 14.5 pt) | bug (check) | (this) | test_native_styles | - | Y (text, fonts, colours, images within 1 pt are the same page) | Y | Delta re-import loses line spacing (4 Docs) |
| 33 | 13 Dec | 5 a.->b. P5.7 verify | The DMS catch-up imported spam a third time (3 copies on b., 1 on a.); the purge handled pairs only | bug | (this) | test_trash_duplicates | - | Y (every unmapped hidden copy beside one mapped copy) | Y | - |
| 34 | 13 Dec | 5 a.->b. P5.7 gate | 2 inbox emails the DMS imported twice (one mapped copy, one unmapped equal to the source); deleted on the operator's word | Google limit (DMS) | - | - | - | N (by hand: the purge keeps to Spam/Trash) | - | Inbox duplicates stay a person's decision |
| 35 | 13 Dec | 5 a.->b. P5.7 gate | p082's photo FAILED on a 503 stayed a failure forever: the retry found no photo (or the same one) and wrote nothing | bug | (this) | test_profile_photos | - | Y (a retry with nothing to copy settles it) | Y | - |
| 36 | 13 Dec | 5 a.->b. UI review | The home pages (Mission Control, Overview) ignore the "Viewing account" picker and showed account 8's empty data; Status said "Email 295 of 300", "Spot checks 267" and 300 rows of "Moved" while the gate read 296/300 | bug (UI) | (this) | test_status_view, Status.test | - | Y (Status is home; stages and accounts read the gate; a clean check counts as moved) | Y | Mission Control/Overview still ignore the picker |
| 37 | 13 Dec | 5 a.->b. P5.7 tally | 7 mailboxes read 1-2 short in the tally while identical in the full check (source repeats Message-IDs); info@'s Drive expected 416 files for 216 on both sides | bug (tally) | - | - | - | N | - | Tally: allow source duplicates as mail_completion does; find info@'s inflated expectation |
| 38 | 13 Dec | 5 a.->b. UI review | One-to-one listed the 100 accepted events as open for a person; Migration detail's run phases read Drive/Mail failed after every account had finished; Verification read 267 users 'Not verified' (Keep and Gmail settings have no comparison) and showed empty 0% cards | bug (UI) | (this) | KnownIssuesPanel, RunPhasesCard, test_parity_automation | - | Y | Y | Keep and Gmail settings still have no one-to-one comparison |
| 39 | 13 Dec | 5 a.->b. P5.7 tally | Lesson 37's info@: 200 files and 44 folders of its 10 shared drives were mapped under it and expected in its own Drive | bug (tally) | (this) | test_tally_items | - | Y | Y | Tally mail counts differ from the count check (7 users) |
| 40 | 13 Dec | campaign | calendar.cancelled_on_source (357ad8e) had no campaign scenario: the campaign test failed | bug (tool) | (this) | test_campaign | changed_after | Y | Y | - |
| 41 | 13 Dec | 5 a.->b. F-disk | With this server's scratch full, each file fell through every route: binaries to a refused server-side copy (502 x 403), Docs to the Docs API rebuild that leaves out images and drawings | bug | (this) | test_drive_engine | F-disk | Y (a full disk stops the file's routes; FAILED, retried once space is back) | after F-disk | - |
| 42 | 13 Dec | GAM review | sharingRateLimitExceeded (403) was counted as pacing but treated as permanent: a grant failed on its first refusal. GAM retries it | bug | (this) | test_core | - | Y | Y | - |
| 43 | 13 Dec | rclone review | The source guard read 300 users one after another (~25 min a look; the 2-minute pace could not hold). rclone runs checkers in parallel | speed | (this) | test_source_guard | - | Y (GUARD_READERS 8) | Y | - |
| 44 | 13 Dec | GAM review | The delegation link did not name the domain or admin login (GAM adds dn/authuser); Quick setup linked the bare console page | ux | (this) | test_dwd_link | - | Y | Y | - |
| 45 | 13 Dec | rclone review (adminless) | A withdrawn or expired personal sign-in (access removed, password changed, a Testing app's 7 days) was not named: every call for that person would fail unexplained | bug | (this) | test_known_issues_run_kinds_dns | unseedable | N (the person signs in again) | Y | Re-send the link from the UI automatically |
| 46 | 13 Dec | 5 a.->b. F-disk | The twin reset deleted t10's guest copy of p030's meeting; Google recorded t10 as DECLINED on p030@b.'s copy, and t10's re-migrated copy landed cancelled (re-accepting or patching it did not undo it; removing and re-adding t10 silently did) | bug (tool) | (this) | data-generator/test_reset_calendar_guests | F-disk | Y (a reset leaves a guest's copy to its organizer) | Y | A repair for a guest copy cancelled while the source is confirmed: remove and re-add the guest silently |
| 47 | 13 Dec | 5 a.->b. F-disk | F-disk read UNVERIFIED: the judge counted the control's 3 extra events (accepted cancellations) as a gap and would not compare | bug (tool) | (this) | test_campaign | F-disk | Y (the control's surplus is no gap; the twin's still is) | Y | - |
| 48 | 14 Dec | 5 a.->b. orchestration | P5.7's nine checks after a migration ran from box scripts in an order a person had to remember (Orchestration 8/10) | missing automation | (this) | test_final_checks | - | Y (final_checks.py: one resumable workflow, a button on Migration detail) | after its live run | - |
| 49 | 14 Dec | 5 a.->b. F-scope | F-scope never ran: the campaign's delegation step started dwd_helper without the console logins (dwd.env is read only by webui._dms_env) | bug (tool) | (this) | test_campaign_executor | F-scope | Y | Y | - |
| 50 | 14 Dec | 5 a.->b. gate | The 4 Docs off parity: the Delta's re-import (_replace_content) never ran native_styles, so each paragraph lost COLLAPSE_LISTS (a first copy gets it put back) | bug | (this) | test_native_modified_time | - | Y | after the Final checks' Delta | - |
| 51 | 14 Dec | full suite | Lesson 41's fix stopped every route on a full disk, also Drive's lossless server-side copy that needs no disk (test_kill_then_rerun_converges); a leftover import and the pinned 403 list also failed the suite | bug (mine) | (this) | test_kill_then_rerun_converges, test_drive_engine | - | Y (skip only routes that stage bytes or lose data) | after the Final checks | - |
| 52 | 14 Dec | 5 a.->b. Final checks | F-scope reset twin t11, then could not sign in and stopped; t11 stayed half-empty on b., the Delta refilled 7 days of mail, and its 75 older link emails held the Final checks' Google import | bug (tool) | (this) | test_campaign | - | Y (a stopped scenario migrates its twins back) | Y | - |
| 53 | 14 Dec | 5 a.->b. watchers | watch_verdict_flip read a repair's mail copies and a purge's deletions as 'no recorded intervening run' (#840, #841, #853); hand deploys logged compact times it never matched | bug | (this) | test_oversight | watchers | Y | after the Final checks | - |
| 54 | 14 Dec | 11 designzgenius | 52,549 + 2,628 'unmapped source' findings were clients' photos inside folders shared in from outside, carried as one shortcut or grant; the check expected each to have its own copy | bug (check) | (this) | test_shared_in_reachable | - | Y (reachable through the handled folder; a COPIED folder's items still checked) | Y | - |
| 55 | 14 Dec | 5 a.->b. Final checks (dms step) | 29 link emails in t09/t10 kept their source links: written during F-disk while a full disk held their files back; the repair copied the files 10 min later and nothing went back to the mail | bug | (this) | test_relink_pending_mail | - | Y (engine records `link_pending`; repair's relink_pending_mail redoes the email once a file it names has a copy) | Y | - |
| 56 | 14 Dec | 5 a.->b. Final checks (dms step) | 4 t11 emails deleted on b. by F-scope's reset after the DMS imported them; the DMS never imports one twice, and the gap repair skipped mail owed to the DMS, so in split mode it could never repair anything | bug | (this) | test_missing_mail_recovery (owed) | - | Y (mail_completion's gap repair passes lost_by_dms) | Y | - |
| 57 | 14 Dec | 5 a.->b. Final checks (dms step) | Each catch-up retried the same 2 emails Google has refused since 9 Dec: a whole import plus a whole count check of 300 mailboxes again, ~2.5 h for nothing | bug (time) | (this) | test_dms_pipeline (same failures) | - | Y (the remainder a run gives up on is recorded; the next run with the same count does not retry) | N (after the Final checks) | - |
