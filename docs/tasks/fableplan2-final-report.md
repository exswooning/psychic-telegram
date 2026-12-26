# fableplan2 final report: a.sarafgloabalexim.com → b.sarafgloabalexim.com

P5.8 of [synthetic-10-plan.md](synthetic-10-plan.md). Written 14 Dec 2026, the last day of tenant work (the
subscriptions end 16 Dec). Every number below was measured on the box (l3novo, account 5) or read from its ledger.
Approval of the migration stays the operator's click.

## Result in one paragraph

300 synthetic users (Business Starter, the tenant's full size) were seeded on a., migrated to b., changed on a. in three
rounds of 540+ edits, caught up by a Delta and Google's import, and checked item by item. The parity gate reads
**PARITY, 300 of 300 users** (15 Dec, 9:00 pm NPT; 95 accepted differences, all events cancelled on a.). Against the
11 rows of the 10/10 test the strict score is in the table at the end; rows 7 and 10 (three repeat runs, an unattended
run) need new tenants after a. and b. end on 16 Dec.

## What moved (ledger, 13 Dec)

| Kind | Count |
|---|---|
| Users | 300 (all DONE) |
| Files / folders | 197,663 / 14,123 |
| Shared drives | 10 |
| Emails in the new mailboxes | 210,704 (231,483 message mappings incl. labels-only and link mail) |
| Calendar events / contacts / tasks | 18,130 / 7,604 / 6,111 |

## The final checks (P5.7)

| Step | Measured |
|---|---|
| Change round a3 on a. | 548 changes (5 refused by Google: share removals) |
| Delta, all services, split mail | 1 h 11 min; 296 users clean, 4 failed on Keep's 90-reads-a-minute limit → paced, re-run clean |
| Delta for the 30 changed users | 10 min |
| Google import catch-up (DMS) | 4 h 44 min; 113 new emails; 1 mailbox read short by the DMS's own check, counted fine directly |
| Manifest check, item by item | **449 pass, 0 fail**, 91 deletions named (a Delta never deletes), 30 superseded by a later change |
| Full one-to-one check, unsampled, 300 users | 2 h 16 min, 16 at a time, **0 incomplete** |
| Parity gate | 264 → 265 (render check fixed) → 294 (operator accepted 100 events cancelled on a.) → 296 (2 doubled inbox emails deleted on the operator's word, 1 photo failure settled) → 290 after the failure tests' resets damaged 10 users → **300 of 300, PARITY** (15 Dec, 9:00 pm NPT) after their repair and a re-check of 15 users (5,103/5,103 mail and calendar items identical) and 2 users' Drive (138/138) |
| Tally, every user, both tenants | 10 min; 292 complete; 7 mailboxes read 1–2 short by the tally's count while identical in the full check (open); info@'s Drive expectation fixed |
| Source guard re-baseline | 300 users, **CLEAN** (0 changes) |

### One-to-one, by service (13 Dec)

| Service | Compared | Identical |
|---|---|---|
| Drive | 211,691 | 211,687 |
| Gmail | 231,647 | 231,647 |
| Calendar | 18,130 | 18,019 (the accepted cancellations) |
| Contacts | 7,604 | 7,604 |
| Tasks | 6,111 | 6,111 |
| Directory | 300 | 300 |

### The last users to reach parity (14–15 Dec)

| Users | What | Fix |
|---|---|---|
| p137 | 11 events left by the 9 Dec no-admin test | guests re-pointed to b. addresses |
| p250, t01, t11 | 4 Docs, line spacing 15 → 14.5 pt after a Delta re-import | re-copied server-side (lesson 50's fix) |
| t09, t10 | 41 Docs/Sheets rebuilt through the API while F-disk filled the disk | re-copied server-side; 9 link emails re-linked (lesson 73) |
| 11 twins | their copy of p030's weekly sync cancelled by twin resets | guests removed and re-added silently (lesson 74) |

## Row 8: recoverable at scale (the 300-user run, 2–9 Dec)

Six failures were caused on purpose during the 300-user run (run 2, started 2 Dec, 6 resumes): a SIGKILL of a Drive
shard, a held ledger lock, an API and web UI restart, a 3-minute network cut, the disk filled to 91 %, and a suspended
user held back from the DMS. Each was resumed from its recorded phase, and the run still ended at row 6's verdict:
PARITY, 300 of 300 (above). Evidence: run_records run 2 (`resumes` 6, `resumed_from` drive), plan State 9 Dec.

## Failure tests (campaign `fp2-live` on l3novo)

| Group | Result |
|---|---|
| Errors (each known kind caused on purpose) | 35 PASS, 14 covered by a unit test, 7 unverified (need a fixture or a failure scenario first) |
| F-disk (scratch disk fills mid-run) | Re-run 13 Dec after the fix: 172 files stopped at the full disk, **0 lossy fallbacks, 0 files lost**, all 44 copied by the repair; disk-full incident opened and closed on evidence. Formal verdict UNVERIFIED because the judge would not compare against a control holding accepted extras (judge fixed, 148d6ac) |
| F-scope (a scope removed from a.'s delegation) | See below |
| F-kill, F-lost, F-stop, F-kill-random | FAIL on this box, from 24 Nov, before the fixes since; their later runs were on the retired VM (plan State, 29 Nov–1 Dec) |

F-scope: _filled in when the run ends_.

## What the campaign taught Bitport (lessons 18–47, 11–14 Dec)

30 issues met in the last four days; every one logged, classified and, where a fix exists, fixed with a test and deployed
([lessons.md](lessons.md)). The largest:

- A Delta now carries label changes and removed shares on mail and files already migrated (it skipped them).
- A full local disk stops a file's copy instead of ending in a lossy Doc rebuild (found by F-disk).
- The source guard no longer stops a client's job for a person's own upload, and reads users 8 at a time (was ~25 min).
- Never move a live ledger: two guards after a hand-run command archived, then corrupted, a client's ledger.
- Status is the home page, correct for any account viewed; four pages that contradicted the gate were fixed.
- From GAM and rclone: share grants retry Google's sharing limit; the delegation link names domain and admin login.

## Score against the 11 rows (strict)

| # | Row | Score | Evidence (16 Dec, 12:30 am NPT; rows 2-5 and 9 updated 26 Dec) |
|---|---|---|---|
| 1 | Every data type exercised | 1 | cohort audit 16 Dec (30 users, all scanned): 57 covered, 0 absent, 0 unprobed; the last absent kind (a file shared in from outside a.) seeded from p001@b to c03@a; Meet recordings unseedable (no API makes one) |
| 2 | Every known error handled | 0.9 | 26 Dec re-judge (fp2-live): 36 PASS + 35 COVERED of 78 = 0.91. Of the COVERED, 2 (run.disk_full, run.db_rollback) are live-causable errors whose causing failure never ran, read by their named offline test; live-only 0.88 |
| 3 | Every failure recovered | 0.3 | 26 Dec re-judge: 7 PASS + 11 COVERED of 57 = 0.32. The 10 failpoints that cannot be caused on a twin (groups, rooms, shared-drive creation, the move out of staging, the import follow-on start) are proven by tests/test_failpoint_recovery.py (kill or lost reply, restart, same ledger and target as a clean run); F-licence by unit test. 35 need fresh twins (a. and b. stopped serving Drive and mail 16 Dec); F-reboot not allowed |
| 4 | Every benchmark can pass and fail | 0.8 | 26 Dec re-judge: 17 PASS + 17 COVERED of 42 = 0.81 (each check proven pass/fail by tests/test_benchmark_truth_table.py); 11 of the COVERED are live faults whose causing failure never ran, so live-only 0.55. Six clean-control benchmarks read UNKNOWN for want of evidence |
| 5 | Every watcher opens and closes | 0.9 | 26 Dec re-judge: 3 PASS + 36 COVERED of 42 = 0.93 (tests/test_campaign_watchers.py opens and closes each offline); 16 of the COVERED are live watchers whose cause never ran, so live-only 0.55 |
| 6 | Parity at scale | 1 | PARITY 300/300 |
| 7 | Repeatable | 0 | needs new tenants |
| 8 | Recoverable at scale | 1 | six failures caused, run still at PARITY |
| 9 | Fast | 0.5 | sampler and analyzer built; the 300-user run predates the sampler. Since 26 Dec the sampler runs always (bitport-sampler, lesson 119), so the next run is read by phase_binding.py with no hand step |
| 10 | Unattended | 0.4 | the final checks were started and resumed by hand |
| 11 | No open code items | 1 | all 4 Phase 6 items resolved: search-first and the nightly campaign dropped (operator, 16 Dec); the USER_WORKERS=2 pin removed (081710c); api_server/webui split by concern (55ea9ce) |
| | **Total** | **7.8 of 11 (7.1/10)** | live-only rule for rows 2, 4 and 5: 7.0 of 11 (6.4/10). The operator chooses which counts (26 Dec) |

## Open, in order

1. Operator, 16 Dec: **cap accepted at about 7**; no new sandbox tenants (only real client tenants). Row 7 stays 0
   (three wipes of a client's tenant are not acceptable). Rows 9 and 10 are proven on the next real client migration:
   started from the UI, nobody acting until the final report, the sampler and phase analyzer running.
2. Automate what was done by hand (lessons 5, 9, 12, 18, 27, 34): the duplicate purge and held-mail clearing before the
   gate; the repair check obeying Stop.
3. The tally's mail count method (7 users); Keep and Gmail settings have no one-to-one comparison.
4. Mission Control's setup panels still read the signed-in account; rename it as the box view.
5. Security, the operator's items: rotate the SSH/sudo password, the designzgenius admin passwords, and
   BITPORT_NODE_TOKEN (echoed 11 Dec).
6. Tear down a. and b. after approval: show a dry run first (staging shared drives, Cloud projects, delegation), then
   verify the old keys fail. Never delete account 3's ledger.
