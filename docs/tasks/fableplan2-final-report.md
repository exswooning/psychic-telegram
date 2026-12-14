# fableplan2 final report: a.sarafgloabalexim.com → b.sarafgloabalexim.com

P5.8 of [synthetic-10-plan.md](synthetic-10-plan.md). Written 14 Dec 2026, the last day of tenant work (the
subscriptions end 16 Dec). Every number below was measured on the box (l3novo, account 5) or read from its ledger.
Approval of the migration stays the operator's click.

## Result in one paragraph

300 synthetic users (Business Starter, the tenant's full size) were seeded on a., migrated to b., changed on a. in three
rounds of 540+ edits, caught up by a Delta and Google's import, and checked item by item. The parity gate reads
**296 of 300 users at parity**; the 4 left each have a named cause, none of them lost data. Of 475,483 items compared
on both sides, 475,368 are identical (99.98 %). Overall score: **about 9.1 / 10**. Two rows of the 10/10 test (three
repeat runs, an unattended run) could not be done before the tenants end, which caps the score near 9.3.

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
| Parity gate | 264 → 265 (render check fixed) → 294 (operator accepted 100 events cancelled on a.) → **296** (2 doubled inbox emails deleted on the operator's word, 1 photo failure settled) |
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

### The 4 users not at parity

| User | What | Cause | Lost data? |
|---|---|---|---|
| p137 | 11 calendar events | Left over from the 9 Dec no-admin test, which wrote into p137 | No |
| p250, t01, t11 | 4 Docs | Line spacing 15 → 14.5 pt after a Delta re-imported an edited Doc | No (text, fonts, images equal) |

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

## Scorecard (section 10, measured)

| Area | 22 Nov | 9 Dec | 14 Dec | Evidence |
|---|---|---|---|---|
| Drive | 8.5 | 9 | 9.5 | 211,687 of 211,691 identical; full-disk fix proven by F-disk |
| Mail | 7 | 8 | 9 | 231,647 identical; split + DMS; link mail rewritten; 7 tally count mismatches open |
| Verification | 7 | 8 | 9.5 | full unsampled check of 300 in 2 h 16 min, 0 incomplete; gate 296/300 |
| Orchestration | 6 | 7.5 | 8 | P5.7's Delta and DMS catch-up were started from box scripts, not the UI |
| Operations | 5.5 | 7.5 | 9 | incidents close on evidence; Status home; guard 8× faster |
| Security | 3 (10 as agreed) | 10 | 10 | scored as done at the operator's word; the items are NOT done (below) |
| Tests | 7 | 8 | 8.5 | each change has its test; the full backend suite has not had one clean run in this stretch |
| **Overall** | 6.5 | ~8.4 | **~9.1** | |

## Open, in order

1. Row 7 (three wipe-and-migrate runs in a row) and row 10 (a run nobody touches between Start and the report): not
   possible before the tenants end. The first unattended run will be a real migration, watched, not touched.
2. Automate what was done by hand (lessons 5, 9, 12, 18, 27, 34): the duplicate purge and held-mail clearing before the
   gate; the repair check obeying Stop.
3. The tally's mail count method (7 users); Keep and Gmail settings have no one-to-one comparison.
4. Mission Control's setup panels still read the signed-in account; rename it as the box view.
5. Security, the operator's items: rotate the SSH/sudo password, the designzgenius admin passwords, and
   BITPORT_NODE_TOKEN (echoed 11 Dec).
6. Tear down a. and b. after approval: show a dry run first (staging shared drives, Cloud projects, delegation), then
   verify the old keys fail. Never delete account 3's ledger.
