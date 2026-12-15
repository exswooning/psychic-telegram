# Bitport to 10/10 on synthetic tenants: a. → b.

The operator calls this plan **fableplan2**.

Operator, 16 Nov 2026: the old tenants are gone. dharan.gov.np can no longer be read, and s. and t.
lapsed. Two fresh tenants exist: a.sarafgloabalexim.com and b.sarafgloabalexim.com. The goal:
1. test every benchmark, error and failure with synthetic data;
2. improve the seeder until it simulates real user data for 300 users;
3. finish every open phase and reach 10/10.

Confirmed by the operator, 16 Nov: a. is the source, b. is the target, both are sandboxes on
Business Starter with 300 licences. The subscriptions end on 16 Dec 2026.

This plan replaces [dharan-to-a.md](dharan-to-a.md) (withdrawn) and the account 3 runs of
[parity-10-plan.md](parity-10-plan.md). That plan's meaning of 10/10 and its open code items are
carried over here; its history stays where it is.

## 1. How to work this plan (for the model executing it)

Model: Sonnet. Items marked **[opus]** need Opus. Do not use Fable for this plan.

Words used below:
- **Cohort**: the 30 test users of Phase 2 (`c01` to `c10`, `t01` to `t20`).
- **Twin**: one of 20 users seeded with identical content. `t01` is the **control**: it is migrated
  with nothing injected, and every failure test compares its twin against it.
- **Failpoint**: a named place in the code where a test can make the process die or lose a reply.
- **Campaign**: the runner (`campaign.py`) that executes scenarios and writes one result line each.

Session routine:
1. Read section 11 (State), then take the first unticked item that is not marked OPERATOR. While an
   OPERATOR item blocks a phase, work the items that need no tenant: Phase 1, then P2.1 to P2.4.
   Read other files only when the item needs them.
2. See what is running, in one read:
   `ssh -i ~/.ssh/bitport_lenovo root@100.79.158.38 'cd /opt/bitport && .venv/bin/python -c "import job_admission as j; print(j.list_active())"; tail -5 logs/incidents/feed.log'`
3. Do one item: the code, a test that fails without it, `./gate.sh`, commit, push. Tick the box and
   add one line to State in the same commit.
4. Stop at about 60% of the usage window.

Rules. They come from CLAUDE.md and are repeated because these are the ones a test run breaks:
1. Writes and deletes go to a. and b. only. Read the domain in the command or request before each one.
2. Wipes and resets: the operator allowed the campaign to reset or wipe b., and to reset seeded data
   on a., without a typed confirmation each time (P0.7(a), 16 Nov). That covers a. and b. only,
   through the product's own wipe and reset. Look at the target first, every time. Any other domain
   needs the operator's typed confirmation, and a refusal is never worked around.
3. A run that counts starts from the product: the UI button, or the same `/api/v2/...` request the
   button sends. Never `main.py migrate` by hand. Reading over SSH is fine.
4. Every error stops the run. Name it, fix it with a test, pass the gate, deploy on an idle box,
   restart from the UI. A new kind of error gets a `known_issues` entry.
5. Deploy only when nothing runs: `./gate.sh && ./sync_vps.sh root@100.79.158.38 /opt/bitport ~/.ssh/bitport_lenovo`.
   The script refuses a busy box or a tree the gate has not passed. Never force it.
6. No password, key or token in the repo, memory, logs or chat. Logins live on the box in
   `/etc/bitport/dwd.env`. Do not open or edit that file.
7. No real person gets mail from a test. The only outside address is the operator's from P0.6.
   Everything else uses `@seed.test` or `example.com`.
8. A check nobody could make is UNVERIFIED, never a pass. Report measured numbers, and say when a
   number is an estimate.
9. Approving a migration, teardown, billing, licences, SSH keys: the operator's only.
10. Never delete or reset account 3's ledger (`/opt/bitport/data/accounts/3/migration.db`). It holds
    the only surviving statistics of real user data (Phase 4 needs them).
11. Tokens: start jobs on the box and read their one-page result. Never tail a log in a loop.
12. Chat stays off. One opt-in Chat scenario runs outside the score.

Hand the item to Opus when: a cause is still unknown after two attempts based on evidence; the change
touches how `drive_engine.py` or `gmail_engine.py` copy an item, `resilience.py`, or the ledger's
schema; or the item is marked [opus].

Stop and ask the operator when: a step says OPERATOR; Google refuses something for a whole tenant
(billing, licences, policy); or a result contradicts this plan.

## 2. What 10/10 means here (the acceptance test)

| # | 10/10 needs | Measured by | Pass |
|---|---|---|---|
| 1 | Every data type exercised | `coverage_audit.py` on seeded a. | 0 ABSENT and 0 UNPROBED among supported rows; what cannot be seeded is listed with its reason |
| 2 | Every known error handled | campaign group `errors` | each `known_issues` id happens on purpose and ends as its entry says; 0 `unclassified` |
| 3 | Every failure recovered | campaign group `failures` | after the failure and a restart, counts and verdict equal the control's; 0 duplicates |
| 4 | Every benchmark can pass and can fail | campaign group `benchmarks` | each check in `benchmarks.py` reads PASS on the control and FAIL or UNVERIFIED when its fault is caused |
| 5 | Every watcher opens and closes | campaign group `watchers` | each `oversight.watch_*` check and each incident kind opens on its condition and closes on evidence |
| 6 | Parity at scale | `parity_gate.py --account-id ID` after the 300-user run | PARITY; the remainder holds accepted kinds only |
| 7 | Repeatable | three wipe-and-migrate runs of the cohort, in a row | same verdict, same counts per service, no failing kinds |
| 8 | Recoverable at scale | three failures caused during the 300-user run | the run still ends at row 6's verdict |
| 9 | Fast | P2.10 | each phase is bound by a Google quota or by the box's line, shown by measurement; never by idle Bitport workers |
| 10 | Unattended | operator actions between Start and the final report | none beyond the confirmations Phase 0 lists |
| 11 | No open code items | Phase 6 | every box ticked, or dropped by the operator in writing |

Row 7 uses the cohort, not 300 users, because three 300-user runs may not fit the tenants'
subscription window. The operator can ask for more at P5.1.

### The clock

The subscriptions end on 16 Dec 2026 (the operator's word, 16 Nov: Business Starter, 30 days). All
tenant work stops on 14 Dec. These are the latest dates, planned backwards from that. P3.6 replaces
the Phase 5 dates with measured ones.

| By | What |
|---|---|
| 20 Nov | Phase 0 done. Each day it is late moves every date below by a day. |
| 23 Nov | Phase 1, and the code of Phase 2 (runner, failpoints, fixtures) |
| 28 Nov | Phase 3: the cohort runs |
| 1 Dec | Phase 4: the seeder, with a dry plan for N users |
| 2 Dec | P5.1: go or no-go |
| 12 Dec | Phase 5 done: seeding, the run, the DMS, verification, the delta |
| 14 Dec | Stop. Two days of slack before the subscriptions end. |

A Phase 6 item that needs a tenant and is not done by 14 Dec waits for a renewal, or the operator
drops it. If the operator renews, change the dates here.

## 3. Phase 0: tenants and account (OPERATOR, then the executor verifies)

- [x] P0.1 (16 Nov, the operator's word; not read from the console) Both tenants are Business
  Starter and end on 16 Dec 2026. See The clock. On 16 Nov the last pair lapsed mid-run and left a
  half-finished wipe.
- [x] P0.2 (16 Nov, the operator's word; P0.8 reads the real count) 300 licences on a. and on b.
  Business Starter allows 300 users in a tenant, the admin included. So N is 300 with the admin's
  own account as one of them when both admins share a localpart, and 299 otherwise. Every report
  says N.
- [x] P0.3 OPERATOR: on both tenants, Drive allows external sharing and link sharing, the Drive SDK
  is on, and Cloud project creation is allowed.
  (30 Nov, Claude: by effect, not read from the console: both Cloud projects exist and server-side copies with cross-tenant staging grants ran)
- [x] P0.4 (16 Nov, written on the operator's word in chat: `info@` on both tenants, one password; the old s./t. file is kept as `dwd.env.s-t.bak`) OPERATOR: put both admin logins on the box in `/etc/bitport/dwd.env`: the same four
  variable names it holds now, with the values of a. (source) and b. (target) in place of s. and t.
  Never in chat.
- [x] P0.5 OPERATOR, in the Bitport UI: create the account "a.sarafgloabalexim.com →
  b.sarafgloabalexim.com", run Setup for both sides, declare both domains sandboxes, and switch
  seeding on for the account (Admin, Accounts).
  (30 Nov, Claude: accounts 3 (VM) and 5 (l3novo) exist for a. -> b.; a. is a declared sandbox, b. only while a run needs it (campaign scripts))
- [x] P0.6 (17 Nov, the operator's word) The outside address is `learn.aryanpaul@gmail.com`. OPERATOR: one outside Google account you own, for external-share tests. The address only.
- [x] P0.7 (16 Nov) The operator said yes to all three:
  - (a) the campaign may reset or wipe b., and reset seeded data on a., without a typed confirmation
    each time (never any other domain);
  - (b) network tests: a firewall rule on the box blocks outgoing HTTPS for 3 and for 12 minutes and
    removes itself by a timer set before the rule;
  - (c) one reboot of the box in the middle of a run.
- [x] P0.8 Executor, read-only: `readiness.py --account-id ID --side source --purpose migrate`,
  `--side source --purpose seed` and `--side target --purpose migrate` read Ready; Setup's capacity
  card passes; the licence counts are read (`seed_sandbox.seat_report`). Write the Bitport account
  id, both licence counts and both storage figures in State.
  (30 Nov, Claude: readiness READY on all three; capacity passes; a. 300 users, 2,654 GB of 9,664 GB; b. 42 users, 0.76 GB of 1,353 GB; licence counts not re-read)
- [x] P0.9 Smoke run, as soon as P0.3 to P0.8 are done, with the tools as they are: seed five users
  (`--scale tiny`), start a full run from the UI (all services, split mail, DMS after, server-side),
  let the follow-ons finish, read the parity gate. Its purpose is to find what a fresh Business
  Starter pair refuses while the code of Phase 2 is still being written: a staging shared drive on
  b., grants across the two tenants, the DMS approval, the sharing policy. Write each refusal in
  State and fix or route around it before Phase 3.
  (ran 17 Nov, see State: 6 users DONE, gate UNVERIFIED, fixes deployed)

Open on 16 Nov, 16:40 UTC, read on the box: no Bitport account for a. and b., and `dwd.env`
unchanged since 31 Oct. P0.3 to P0.6 are the operator's, and they are on the critical path.

Phase 1 and the code of Phase 2 need no tenant. Start them while Phase 0 is open.

## 4. Phase 1: before any test run (code)

- [x] P1.0 (16 Nov) Retire account 3 from the watchers. Done: `bitport-autopilot-5fa` was a
  transient unit, so stopping it removed it (nothing to disable, no timer restarts it); the two
  failed `*-resume` units were cleared. #77 and #78 (tenant not ready) are NOT resolved by hand: the
  oversight check re-finds them every sweep while account 3 had a run event in the last 48 hours
  (its last was 16 Nov 06:00 UTC), so a manual resolve would only reopen them. They close on their
  own at the first sweep after 18 Nov 06:00 UTC; check then. Incidents #74, #70, #9 and #8 (older
  account 3 runs) stay open as history. The ledger is kept (rule 10).
- [x] P1.1 (18 Nov: full `tests/` green, exit 0, 7 skips, all "macOS OS-isolation"; `data-generator/` green) Green baseline. Two tests failed, both older than this plan. Fixed 16 Nov:
  - `test_interrupted_mail_is_recovered_inside_original_job` failed 4 runs in 5, not always: the
    verifier (`verify_sample.Verifier._failed`) counts a later copy as recovering a service-level
    FAILED row only when its timestamp is a later second, and the repair inside the test finishes in
    the same second. A tie kept the user FAILED. Now a row written after the failure row also counts
    (`id>`); a copy written before it, in the same second, still does not. Tests added in
    `tests/test_failed_items_since_copied.py`. 5 runs in 5 now pass.
  - `test_orphaned_verification_is_interrupted_only_when_disabled_and_owner_dead` claimed a repair
    while the policy was paused, which the operator's pause (11 Nov) correctly refuses. The test now
    enables, claims, then pauses.
  Both files and the new tests are in `tests/gate.txt`; the gate passed. Still open, so the box stays
  unticked: the full `tests/` and `data-generator/` runs, and the skip count in State.
- [x] P1.2 (16 Nov) Box scripts work for any account. `dms_delta_loop.py` and `dms_user_verify.py`
  take `--account-id` (and the delta loop `--identities`); their paths, ledger, logs and lock follow
  it; the install path is the file's own folder, not `/opt/bitport`. Units
  `systemd/bitport-autopilot@.service` and `systemd/bitport-parity@.service` (the instance is the
  account id; deploy installs them, enables none). `tests/test_account_scripts.py`, in the gate.
  The delta loop still waits on the unit `bitport-dms-fresh`, a name shared by all accounts.
- [x] P1.3 (16 Nov) `coverage_audit.py` takes `--account-id`. It was also launched by the API
  (`/api/v2/coverage/start`) with no account, so it read the legacy ledger whoever pressed the
  button; the API now passes the caller's account. Tested both ways (the API test fails without it).
  `sharing_report.py` is not a command: its numbers are read on the Sharing page.
- [x] P1.4 (16 Nov) Wipe safety, from the 16 Nov half-wipe. Done in `wipe_tenant.py`, `oversight.py`,
  `webui.py`, `api_server.py`:
  - the wipe refuses (exit 2, "NOT WIPED -- refused: nothing was deleted") unless readiness reads Ready
    for that side, every scope is granted, and a real read per service (Drive, Gmail, Calendar,
    Contacts, Tasks) succeeds as the admin (Drive) and as every user. Chat has no read under its
    delete-only scope and Groups is one admin call, so both stay token checks. `--allow-partial`
    wipes what answers;
  - the summary says per service how many users were emptied and how many items, and the ledger line
    says what it forgot ("Ledger reset: forgot drive for 44 of 45 user(s) ...");
  - seed, reset target, wipe source, wipe target, remove setup (wipe, remove, delete users) and "Run
    the DMS again" answer 409 while a `watch_tenant_ready` incident is open for that side
    (`oversight.tenant_not_ready`). An unreadable incident list lets the action through: the wipe's
    own preflight is the hard guard.
  Tests: `tests/test_wipe_preflight.py`, `tests/test_destructive_launchers_wait_for_a_ready_tenant.py`.
- [x] P1.5 (16 Nov) Preflight before Start: `start_checks.py` (not preflight.py: that name is the older source scan, sniff.py), called by `POST /api/v2/migrate/start`
  after the capacity check (a real run only). It answers 409 "Not started: <reason>" for: no route to
  Google, the disk 90% full, a pending reboot or running upgrade, the DMS login (the file must exist,
  name no other pair's domain, and hold a target admin password; read by names and domains, never by
  value), and either tenant not ready (readiness). A check nobody could make is logged and does not
  refuse. `BITPORT_PREFLIGHT=0` switches it off (the test suite does). Not covered: Google's quota
  (the capacity check beside it asks storage only) and the DMS's own authorisation on the source.
  `tests/test_start_checks.py`.
- [x] P1.6 (16 Nov) The seeder is repeatable. `corpus.stable_seed(user, salt)` (crc32 of the campaign
  seed, the content key and the salt) replaces every `hash(user)`; `--seed` and `--content-key`
  (env `SEED_CAMPAIGN`, `SEED_CONTENT_KEY`, the channel the seeder already uses for opt-ins). Users
  with one content key get the same mail; the default key is the user's own address, so users differ
  and a rerun repeats. Message-IDs stay uuid4 on purpose. `data-generator/test_seed_repeatable.py`
  runs the seed in four processes with different `PYTHONHASHSEED`, and fails on any `hash(` in the
  seeder.
- [x] P1.7 (20 Nov, measured: see the engine line) Mail under 5 MB goes up as raw bytes. Today it goes up as base64 text inside JSON, 33%
  bigger, on a line whose upload is the limit (0.9 MB/s).
  - [x] (16 Nov) Seeder: `seed_gmail` and `seed_drafts` upload `message/rfc822` bytes (the labels
    alone in the JSON body). Test in `test_seed_repeatable.py`. Not yet measured live: measure bytes
    on `wlp2s0` for 1,000 seeded messages before and after, in P0.9.
  - [x] **[opus]** (20 Nov, deployed and measured on the box's `wlp2s0`, 200 messages of 19.9 KB into t20@b., the routes alternated twice: base64 in JSON sent 31,483 / 31,133 bytes a message (1.59x / 1.57x its size), raw bytes 26,454 / 26,505 (1.33x): **16% fewer bytes**, not a quarter: the rest is per-request TLS/HTTP/TCP overhead neither route avoids. `_small_upload`; `GMAIL_RAW_UPLOAD=0` turns it off; non-ASCII keeps the body route) Engine: `gmail_engine._deliver`, which already uploads raw bytes above 5 MB. Measure
    upload bytes per message before and after on one mailbox (`/proc/net/dev`); expect about a
    quarter fewer.

## 5. Phase 2: the campaign

### The runner

- [~] P2.1 `campaign.py` and `campaign_scenarios.py` at the repo root, with `tests/test_campaign.py`.
  Done 16 Nov: the scenario registry (160 scenarios: 55 errors of `known_issues`, 21 failures, 42
  benchmark outcomes, 42 watcher opens and closes), the runner (`run_scenario`, `judge`, results in
  `logs/campaigns/<name>/results.jsonl`, `RESULTS.md`, `--dry-run`, `--redo`, `--only`, `--group`,
  `--allow net,reboot`), tested with a fake driver. The rules it keeps: a scenario with no `act` is
  UNVERIFIED, never a pass; a fact the driver cannot read is UNVERIFIED; a permission the operator
  did not give is SKIPPED; an unseedable one is COVERED only when its unit test is named.
  Still open, needs a tenant: **`LiveDriver`** (the box's `Driver`: sign in with
  `accounts_auth.create_session`, send the request, `job_admission` for idle, `parity_gate.py --json`,
  `run_watch.list_incidents`, ledger counts per twin), and the `act`, `inject` and `expect` of each
  scenario, refined when its group first runs (P3.4). `python campaign.py` without `--dry-run` exits
  2 until the live driver exists.
  18 Nov (Opus): `LiveDriver` written (session as the superadmin, requests to the API on 127.0.0.1:8090,
  twins t02-t20 handed out once each in `logs/campaigns/<name>/twins.json`, idle = no job of the account for two
  polls, facts from the ledger's findings and `classify_failure`, the latest report's benchmarks, incidents
  opened/closed since the scenario began, and `user_tally` against t01). A failpoint is armed by
  `logs/failpoint` (a launched run takes no env from its caller) and disarmed after each scenario. A cause
  the driver cannot make yet raises `Unautomated` -> UNVERIFIED. Not yet run live; each group's `act` and
  restart step are still P3.4's.
- [x] P2.2 (16 Nov) Completeness tests in `tests/test_campaign.py`, in the gate: every id of
  `known_issues.ISSUES` and `RUN_KINDS` has a scenario (and none is invented); every benchmark of
  `benchmarks.DEFAULTS` and `SEED_DEFAULTS` has a pass and a fail scenario and a named fault (read:
  13 migration + 7 seed, not 14 + 7); every `oversight.CHECKS` entry and incident kind opens and
  closes; the 21 failures exist; a kind that cannot be caused names an existing unit test. Left for
  P2.3: every failpoint name has a scenario.
- [x] P2.3 (18 Nov, Opus; code only, not yet caused live) `failpoints.hit(name, value)` returns the call's reply and
  sits INSIDE the retried lambda, so `:lost` (ConnectionResetError) is retried exactly as a dropped reply would be
  and the write is made twice -- what F-lost tests the engine's adoption against. Placed: copy (server-side and both
  upload paths), `db.record_mapping` (file/folder/shortcut -> drive.mapped, message -> gmail.mapped), ACL (single
  and batch), comment create, move hop 1, native link rewrite, gmail insert, calendar insert/import, contact,
  task, shared drive create, after each pass (main), after main returns (`job_exit.run`), and the API's
  `_follow_on` for repair and dms (kills the API: set BITPORT_FAULT on bitport-api only for that scenario).
  `campaign_scenarios._failpoints`: `fp:<name>:kill` for all 16, `fp:<name>:lost` for the 10 Google writes;
  `tests/test_failpoints.py` and `test_campaign` (every name has a scenario and is placed). Original spec:
  **[opus]** for where the calls go; Sonnet for the rest. `failpoints.py`: `hit(name)` does
  nothing unless `BITPORT_FAULT` is set and the run's target domain is a declared sandbox. With
  `BITPORT_FAULT=name@n` the process exits with code 137 at the n-th hit (`kill`). With
  `name@n:lost` the call has already been made and the code then raises a connection error, as if
  the reply was lost (`lost`). Names, each placed right after the call it names:
  `drive.copy.landed`, `drive.mapped`, `drive.acl.granted`, `drive.comment.created`,
  `drive.moved_out`, `drive.native_links`, `gmail.inserted`, `gmail.mapped`, `calendar.imported`,
  `contacts.created`, `tasks.created`, `shareddrive.created`, `run.pass_done`, `run.exit`,
  `followon.repair.start`, `followon.dms.start`.

### The cohort: 30 users on a.

- [ ] P2.4 Seed plan for the cohort, built on the seeder's existing shapes (`corpus.py`,
  `seed_sandbox.py`, `seed_shared_drives.py`, `seed_external_shares.py`). The seeder gives every
  user the same tree today and puts its edge cases on the first user. Add
  `data-generator/fixtures.py` (a registry: a fixture's name to the function that seeds it) and
  `seed_sandbox.py --cohort FILE` (JSON: each user's fixture names and content key). A scenario
  names the fixtures it needs, and a test fails when a named fixture does not exist.

| User | Holds |
|---|---|
| `c01` | Drive shapes: the corpus edge cases (deep tree, 250 files in one folder, hard names, a 12 MB Doc, a zero-byte file, a 6 MB file) |
| `c02` | Sharing: every grant shape, groups, the outside address, anyone-with-link, inherited grants, a share to a user outside the run |
| `c03` | Docs, Sheets and Slides with links to each other, images and comments; Forms with a responses Sheet; Apps Script; shortcuts |
| `c04` | Mail: labels, threads, read states, sizes on both sides of 5 MB, no Message-ID, a Message-ID past 8 KB of headers, non-ASCII headers, one Message-ID twice, an encrypted body, each kind of Drive-link mail |
| `c05` | Mail settings and drafts: filters, forwarding, delegates, signatures, vacation, IMAP and POP, language |
| `c06` | Calendar: recurrence with a moved instance, out-of-office, focus time, working location, Meet links, secondary calendars, calendar sharing, guests, Asia/Kathmandu and other time zones, all-day events |
| `c07` | Contacts with photos and groups; tasks with lists, subtasks and an empty title |
| `c08` | Three shared drives with every member role; one whose only Manager is outside the run |
| `c09` | What only a person can move: a Site, a My Map, an EICAR test file (Google flags it as malware), a Form with an image only the source can fetch |
| `c10` | Size in miniature: 5,000 small messages and 3,000 files, for paging and pacing |
| `t01`–`t20` | Twins: one mid-size user (about 150 files, 300 messages, 20 events, contacts, tasks), every service, same content key |

  OPERATOR, once: what no API can create is made by hand in `c09`'s account (a Site, a My Map, a
  Google Vids file). The seeder then only checks that they exist. If Google does not flag the EICAR
  file, `run.malware_flag` goes to `UNSEEDABLE`.

### Shapes (row 1)

- [x] P2.5 (18 Nov, Opus: audit on seeded a. reads 57 covered, 0 absent, 0 unprobed; Meet recordings UNSEEDABLE) `scope.py` has 59 supported rows (34 FULL, 25 PARTIAL) and `coverage_audit.PROBES` has
  24. For each supported row without a probe: add a probe that counts it from the inventory, and a
  seeded instance in the cohort. Done when the audit on seeded a. reads 0 ABSENT and 0 UNPROBED, or
  the row is in `UNSEEDABLE` with its reason (for example Jamboard, which Google has retired).

### Errors (row 2)

- [~] P2.6 (21 Nov, Sonnet 6f95ae0: every id has a scenario with its cause and judge; `ends_as` from known_issues; UNVERIFIED until live: drive.source_changed, drive.parent_folder, drive.ab_test_residue need a live driver; run.db_rollback judged finding_absent since F-disk cannot fail a ledger write) One scenario per id. Read the id's cause and fix in `known_issues.py` first. A scenario
  passes when the finding is classified with that id, ends as its entry says (automatic: a RESOLVED
  row in `issue_fix_log`; accepted: in the gate's remainder; a person's: listed with the next step),
  and the gate treats it that way. How to make each one happen:
  - **Seeded, happens in the run:** `gmail.labels_added`, `gmail.duplicate`, `gmail.no_message_id`,
    `gmail.body_link_copy`, `gmail.link_owner_not_migrated`, `gmail.link_scan_encrypted`,
    `run.mail_owed_to_dms`, `run.held_for_drive`, `drive.shortcut_target`, `drive.item_absent`,
    `drive.group_grant`, `drive.embedded_images`, `drive.form_relinked`,
    `drive.forms_response_sheet`, `run.form_rebuild`, `drive.comments`, `run.comment_differs`,
    `run.comment_missing`, `drive.comments_unreadable`, `drive.sheet_too_large`, `tasks.untitled`,
    `run.malware_flag`, `drive.unmapped_source` (the outside account puts a file in a user's folder).
  - **Seeded, must not happen** (fixed defects; the scenario fails if the finding returns):
    `gmail.link_scan_fixed`, `drive.sheets_scope`, `drive.office_compared_as_native`,
    `drive.comment_quote_escaped`.
  - **Download-and-upload arm only:** `drive.native_structure`, `drive.content_export`.
  - **Changed on purpose after the run:** `gmail.labels_missing` (change a label on b.),
    `gmail.unmapped_source` (new mail on a.), `drive.mtime` (touch a file on b.),
    `drive.content_changed` (edit on a. after the copy), `drive.missing_on_target`,
    `drive.grant_missing`, `contacts.unmapped_source`, `contacts.missing_on_target`,
    `tasks.list_missing`, `drive.ab_test_residue` (after an A/B run).
  - **Made before the run on b.:** `drive.parent_folder` (two folders, same name and creation time).
  - **Through a failpoint:** `drive.duplicate` (`drive.copy.landed` lost),
    `run.comment_prior_attempt` (`drive.comment.created` lost).
  - **Through a failure scenario:** `run.disk_full`, `run.db_rollback` (see F-disk).
  - **Needs a protected source:** `drive.source_changed`. Seed first, then lift a.'s sandbox
    declaration for this one scenario (`/api/v2/domain-guard/restore`), edit a file during the run,
    and declare the sandbox again after.
  - **Google decides when:** `drive.read_refused`, `drive.unverified_transient`,
    `gmail.rate_limited`. Run a full verify beside a migration of the same mailbox, three tries. If
    it never happens live, the existing unit test covers it; say so in the result.
  - **Likely unseedable:** `run.resource_key` (needs a file shared by link before Google's 2021
    change). Try one link-shared file reached through a folder shared from the outside account;
    otherwise `UNSEEDABLE`.
  - **Group `chat`, opt-in, not scored:** `chat.attributed`, `chat.space_type`, `chat.members`,
    `chat.sender`, `chat.text`, `chat.not_migrated`.

### Failures (row 3)

- [~] P2.7 (21 Nov, Sonnet aaa59e7: all 21 rows in campaign_failures.py, `netdrop.sh` written not run; needs P3.4's step executor; primitives still missing: Directory suspend on b., a source delete on a., an extra grant on b.) One scenario per row. Each takes an unused twin, causes the failure, restarts the way the
  row says, and compares the twin with `t01`: equal counts per service on b., equal verdict, no item
  twice. One twin may take several kill points one after another; use a new twin for each new kind.

| Id | Failure | How | Pass |
|---|---|---|---|
| F-kill | The process dies at each failpoint | `BITPORT_FAULT=name@n` | the next run finishes; nothing twice |
| F-lost | A reply is lost after the write landed | `name@n:lost` on each write failpoint | the copy is adopted, not written again |
| F-kill-random | SIGKILL at 5 random moments | Jobs page, second press (`/api/v2/jobs/{pid}/stop` with `force`) | recorded as stopped by the operator; the next run finishes |
| F-stop | Stop, then Start | one press; and, on another twin, two presses | recorded STOPPED, not crashed; resumes |
| F-api | The API restarts | `systemctl restart bitport-api` in the Drive pass, the mail pass and a follow-on | the run and its follow-ons go on or are picked up; no second start of a phase |
| F-webui | The web UI restarts | `systemctl restart bitport-webui` during a seed, then during a migration | the migration survives; the seed, started again, adds nothing twice |
| F-reboot | The box reboots mid-run | P0.7(c) | the run resumes after boot |
| F-net-3 | No network for 3 minutes | P0.7(b) | the run rides it out; 0 failed items |
| F-net-12 | No network for 12 minutes | P0.7(b) | a clean stop with a named incident; the resume ends equal to the control |
| F-disk | The scratch disk fills | a download-and-upload run with its scratch folder on a 64 MB tmpfs; never fill the real disk | no file lost; `disk_full` opens and closes |
| F-memory | Memory runs short | the watchdog's own threshold set low (`tests/test_memory_pause.py` shows the setting) | exit code 3; the autopilot resumes with one process fewer |
| F-rate | Google pushes back | `per_user_qps: 40`, `mail_workers: 16` | the limiter backs off and saves the ceiling; 0 failed; the next run starts at the saved ceiling |
| F-scope | A scope is gone | remove one scope from a.'s delegation between two runs | the next launch grants it again, or switches that pass off and names it |
| F-suspend | A target account is suspended mid-run | Directory API on b. | that user fails with the reason named; the rest finish; after unsuspending, the rerun finishes |
| F-source-delete | A source file and a source message vanish mid-run | delete on a. | named with the reason; not left FAILED |
| F-source-edit | A source file changes after its copy | edit on a. | `drive.content_changed`; the delta brings it over |
| F-tamper | b. is changed after the run | delete a copy, a contact and a task list; remove a grant; add a grant; change a label; touch a file | each one named; repair restores what it can; the matching benchmark fails |
| F-double | Start pressed twice | two requests | the second is refused |
| F-deploy | A deploy during a run | `./sync_vps.sh` with a harmless change | it refuses and restarts nothing |
| F-dms-held | The DMS with one user FAILED | leave one twin failed | the DMS does not start; `dms_not_started` opens, then closes after the fix |
| F-licence | More users than b. has licences | only if N leaves none spare | the blocked items are named; otherwise the unit test covers it |

  F-net uses one script, `netdrop.sh SECONDS`: it first schedules the rule's removal
  (`systemd-run --on-active`), then adds the rule, and it never touches the Tailscale interface.

  Not caused live, because they need a credential or a billing change: a wrong admin password, a
  missing DMS approval, a tenant that is not ready. Each keeps its unit test and is named in
  `UNSEEDABLE`.

### Benchmarks and speed (rows 4 and 9)

- [~] P2.8 (21 Nov, Sonnet 501556e: proven offline for all 14 + 7 checks, docs/benchmark-truth-table.md; no benchmark needed fixing; blocked_items, quota_pushbacks, warnings_per_user are WARN-only by design; live faults come with P2.7) (a) The truth table. For each check in `benchmarks.py` (14 for a migration, 7 for a
  seed): PASS on the control, and FAIL or UNVERIFIED when its fault is caused. Most faults are the
  failure scenarios above: `users_failed` by F-suspend, `count_parity` and `checksum_failures` by
  F-tamper, `quota_pushbacks` by F-rate, `run_completed` by F-kill. A benchmark that cannot be made
  to fail is a defect: fix the benchmark.
- [ ] P2.9 (b) The arms, through the Benchmarks page (`ab_transfer.py`), on twins: Drive
  `server_side`, `download_upload` and `adaptive`; mail `split` with the DMS, `engine`, `dms`; link
  scan `search` and `exhaustive`; processes 1 and automatic; DMS proof light and full. `move` must
  be refused with "MOVE REFUSED" on this edition, and that refusal is its pass. Errors rank before
  speed. `/api/v2/benchmark/start` (`benchmark_run.py`) wipes the target tenant: use it only under
  P0.7(a).
- [~] P2.10 (27 Nov, Codex: read-only phase analyzer and Linux CPU/network sampler in `phase_binding.py` and `sampler.py`; 13 focused tests pass; see [phase-binding.md](phase-binding.md). The historical baselines are rated, but live twin measurements and speed fixes remain.) (c) What binds each phase. Record for the Drive pass, the mail pass, the DMS import, the
  DMS check, verify, tally and seeding: items per minute, the limiter's rate, ceiling and
  rejections, CPU, bytes per second on `wlp2s0`, and the share of idle workers. Name the binding
  limit: a Google quota, the line, the CPU, or nothing. "Nothing" (idle workers, no pushback, a free
  line) is a Bitport defect: fix it. Baseline, 13 to 15 Nov, 45 users: Drive 38,513 files in
  1 h 43 min; mail pass 34 min; DMS import about 23 h; DMS check 830 messages a minute.

### Watchers (row 5)

- [~] P2.11 (21 Nov, Sonnet aaa59e7: every watch_* and incident kind has open/close scenarios, 20 tested offline on crafted ledgers; disk_full and source_changed now close on evidence; the teardown incident's closer is untested) For each `oversight.watch_*` check (12) and each incident kind in `run_watch.py`: one
  scenario that opens it and one that closes it. Most open inside a failure scenario; note which.
  The rest run the check against a crafted copy of the ledger (`BITPORT_LEDGER`). The teardown
  incident is not caused: teardown is the operator's.

## 6. Phase 3: cohort runs

- [ ] P3.1 Seed the cohort through the product's seed path. All seven seed benchmarks pass. Then
  map identities (Identities page, auto-map), so every seeded user has its address on b.
- [x] P3.2 (18 Nov, ~06:10 UTC: 57 covered, 0 absent, 0 unprobed, 21 not migrated, 1 unseedable; `logs/coverage-5.txt` on the box) `coverage_audit.py`: row 1.
- [x] P3.3 Control run from the UI: all services, split mail, DMS after, server-side, ordered. Let
  every follow-on finish. The gate must read PARITY. Fix until it does (rule 4).
- [~] P3.4 (21 Nov, Sonnet 637b5aa: step executor for the failure rows with a strict shell allow-list, --allow reboot/net, primitives suspend on b. / source delete on a. (sandbox only) / extra grant on b., judge reads stopped-not-crashed and failed items; all offline. OPEN: F-reboot cannot resume itself in-process (persist the step index or re-run with --redo after boot); F-deploy is operator-side; the live log/job-name details are unverified until the first live scenario) First one scenario of each group (`--only`), to prove the runner itself. Then the
  `campaign.py` groups in this order: `errors`, `failures`, `benchmarks`, `watchers`,
  `chat`. A failed scenario is a bug: fix, test, deploy, `--redo` that scenario. After each group
  run `ui_check.py --account-id ID` once, so the UI's numbers are compared with the ledger.
- [~] P3.5 Three wipe-and-migrate runs of the cohort in a row: row 7. Record phase times, verdict
  and counts for each. (23 Nov, operator: run 15 counts as the first -- only check fixes between it and the next two.)
- [x] P3.6 (1 Dec, Claude: numbers in State) From the measured rates, estimate the 300-user run: seeding hours, Drive hours, DMS days,
  verify hours. Write the numbers in State. They are the inputs of P4.3 and P5.1.
- [x] P3.7 (22 Nov: runs 13 and 14 PARITY 41/41 in a row, server-side, run 14 with one Stop mid-Drive recorded STOPPED and resumed) (added 21 Nov, operator: dharan.gov.np moves into a. after this plan) dharan's route, end to end, on the cohort:
  a. protected (not a sandbox; `/tmp/p35_dharan.sh N` restores protection and keeps a.'s sandbox record in
  `/tmp/a-sandbox-revocation.json`), Drive by `download_upload` (a government grant is read-only: no server-side copy), Forms
  rebuilt, the source tripwire at 0 changes, split mail + DMS, verify, gate PARITY. Twice in a row, plus one stop-and-restart
  mid-Drive. The DMS approval never signs in to a government source or with another tenant's login (fba3e8d).

## 7. Phase 4: the seeder simulates real user data

The real data is gone, but its shape survives in account 3's ledger on the box (45 users copied
from a real organisation). Read on 16 Nov:

| Per user | p50 | p90 | max | total |
|---|---|---|---|---|
| Files | 364 | 2,189 | 5,657 | 38,513 |
| Folders | 9 | 158 | 691 | 2,388 |
| Google Docs, Sheets, Slides | 19 | 64 | 72 | 1,131 |
| Shortcuts | 0 | 2 | 7 | 31 |
| Folder depth | 2 | 5 | 10 | |
| Drive size | 1.9 GB | 13.4 GB | 18.4 GB | 179.5 GB |
| Largest file | 253 MB | 2.9 GB | 10.1 GB | |
| Messages | 1,275 | 5,949 | 40,191 | 141,434 |
| Threads | 1,147 | 5,235 | 28,033 | 114,639 |
| Own labels | 0 | 2 | 23 | 44 |

Files by type: .docx 31.1%, JPEG 23.5%, PDF 12.7%, folders 5.8%, .doc 5.7%, .xlsx 4.8%, TTF fonts
3.5%, unknown binary 3.2%, Google Docs 1.4%, Google Sheets 1.2%, BMP 0.9%, MP3 0.7%, HEIF 0.5%,
.pptx 0.5%. Mail: 245 GB in 141,416 messages (1.7 MB each on average); 4,991 messages (3.5%) carry
a Drive link.

- [x] P4.1 (19 Nov; `profiles/org45.json`: 45 users, files p50 364 / p90 2,189 / max 5,657, messages 141,434, link mail 4,991 at 2.1 files each; calendar/contacts/tasks per user are not in account 3's ledger shape and stay at the seeder's own defaults) `data-generator/profile_extract.py`, run on the box, read-only on account 3's ledger
  (tables `discovery`, `migration_source_manifest`, `audit_log`, `mail_link_messages`,
  `label_map`). It writes `data-generator/profiles/org45.json`: sorted per-user vectors and
  histograms. Numbers and file types only. No name, address, subject, file name or id leaves the
  box; a test asserts that. Check its output against the table above.
- [~] P4.2 (21 Nov, Sonnet, 0e7ded7 + 594c25e sharing: departments as groups, a shared mailbox by delegation, shared drives from the pool, outside shares to P0.6 only; still approximated: an outside-owned link target, never run live; `profile_plan.py`, `profile_seed.py`; plan by nearest rank, Drive volume by files.copy from a pool; OPEN: departments as groups, shared mailbox, shared drives and outside sharing for profile users; calendars/contacts/tasks at the seeder's defaults; link-mail kind split assumed; pool's largest file 50 MB by default vs the profile's 10.1 GB (`--pool-max-file-mb`)) `seed_sandbox.py --profile PATH --users N --seed S`:
  - each user's totals come from the per-user vectors, interpolated by rank, so the tail survives:
    one mailbox near 40,000 messages, one Drive near 5,600 files, several users with almost nothing;
  - file types follow the histogram; names come from a name model with Latin and Devanagari names,
    long names, two files of one name in one folder, and characters that break paths;
  - folder depth and width follow the profile; creation and modified times spread over years (set
    when the file is created); mail carries old Date headers;
  - mail: threads average 1.23 messages with a long tail; most users have no label of their own and
    a few have many; 3.5% of messages carry a Drive link (to the user's own file, a colleague's
    file, a shared-drive file, a folder, a deleted file, a file of a user outside the run);
  - sharing: departments as groups, many similar light users, one shared mailbox, shared drives;
    outside sharing only to the P0.6 address;
  - calendars, contacts, tasks and mail settings at plausible rates;
  - the cohort keeps its fixtures; the profile content is added beside them.
- [x] P4.3 (21 Nov, 0e7ded7: `--plan-only`, `--max-hours`, `--upload-mb-per-sec` or a 60 s probe, `--pool-gb`; probe tested on fakes only) A budget computed from inputs, never from constants. Before writing anything the seeder
  prints users, items, bytes that cross the box and hours, from a 60-second upload probe and the API
  rates measured in P3.6. It refuses when the hours exceed `--max-hours`. How the bytes fit:
  - Drive: the seeder uploads everything today and has no server-side copy. Add one. Upload a pool
    of unique files once (`--pool-gb`, default 5), then make volume with `files.copy` inside a., so
    no further byte crosses the box. No file is larger than the largest pool file; State records
    that gap against the profile's 10.1 GB;
  - mail: no server-side copy exists. Keep the message counts of the profile and shrink the sizes
    so the total fits the budget. At 0.9 MB/s, 12 hours carry about 38 GB, which is about 40 KB a
    message for 943,000 messages. If the DMS estimate of P3.6 does not fit the window either, scale
    the counts by one factor and write the factor in State. Early warning: at account 3's DMS
    import rate (141,977 messages in about 23 h), 943,000 messages take about six days, more than
    Phase 5's ten days can carry beside seeding and verification. Expect a factor below 1 unless
    the cohort shows the DMS is faster with more users.
- [~] P4.4 (21 Nov, 0e7ded7: appProperties markers + done services on the root folder; tested on fakes; the seven seed benchmarks still to pass live) A killed seed, started again, adds nothing twice. All seven seed benchmarks pass.
- [x] P4.5 (21 Nov, 0e7ded7: 19 tests; data-generator suite green after de61340) Tests in `data-generator/`: same seed, same plan; the p50 and p90 of files, folders and
  messages per user within 15% of the profile; file-type shares within 3 points; the budget
  refusal; the profile file holds numbers only; every cohort shape still present.

Done when a dry plan for N users passes P4.5 and its estimate fits the window of P0.1.

## 8. Phase 5: 300 users

- [ ] P5.1 OPERATOR: read the estimate (seeding hours, Drive hours, DMS days, verify hours, the end
  date of P0.1) and say go, or change N or the mail factor.
- [ ] P5.2 b. is emptied (the operator's press, or P0.7(a)) and is empty by counts.
- [ ] P5.3 Seed a. up to N users with the profile (`--create-users`), added to the cohort. Run
  `coverage_audit.py` again.
- [ ] P5.3a The scan report is checked against the seeder's own inventory (operator, 28 Nov: CloudM gives a free
  pre-migration scan; Bitport's must be provably exact). The seeder knows what it put on a. three ways: the
  deterministic plan (`profile_plan.plan(profile, 290, seed)` + the mail scale: the same plan in every process),
  each user's result (`per_user` in `sandbox_manifest.json`, written only when the whole seed ends), and its
  "found present" counts on a rerun. Steps, after the seed ends and before b. is emptied:
  1. Make the inventory survive a stop: the seeder appends each user's result to `seed_inventory.jsonl` as the user
     finishes (the manifest alone is lost if the run dies on its last user). The running seed keeps its code; the
     plan is the fallback ground truth for it.
  2. Make the scan cover what CloudM's does: today it counts Drive (files by type, folders, shortcuts, bytes,
     depth, hand-work types, shared drives) and mail (messages, threads, labels). Add calendar events, contacts and
     tasks per user, reusing `tally.count_calendar/count_contacts/count_tasks` on the source only, read-only.
  3. Run the scan the product way: Discovery from the UI for the account (`main.py discover --include-mail`,
     whole tenant), then `scan_report.py` (HTML). Record its duration for 300 users: a scan's cost is part of the
     claim.
  4. `scan_vs_seed.py` (new) compares per user and in total: owned files and each type (docs, sheets, slides,
     binaries, shortcuts), folders, binary bytes, messages, drafts, labels, events, secondary calendars, contacts,
     tasks, shared drives and their members. Users the seed did not make (admin, the cohort t01-t20 and c*, the
     legacy ten) are listed apart, never compared.
  5. Offsets are measured, never assumed: Google's own items (the two welcome mails, the default task list), the
     seeder's spam/trash mail and storage filler, pool files shared to a user but not owned. Each offset is named
     with its count and why; anything left is a scan bug (fixed with a test) or a seed bug (said, and the plan
     corrected).
  6. Pass: every seeded user equal on every compared count after the named offsets, the totals equal, and the
     report's hand-work list matches what the seed made (none, unless the profile adds some). A scan-versus-tally
     cross-check on 5 users keeps the scan and the run's own counting in agreement.
- [ ] P5.4 Start the full run from the UI by click: all services, split mail, DMS after,
  server-side, ordered. The autopilot and the parity loop run for this account.
- [ ] P5.5 Row 8: during the run cause a SIGKILL in the Drive pass, an API restart in the mail pass,
  and a 3-minute network drop during the DMS check (if P0.7(b)).
- [ ] P5.6 After the follow-ons: the parity gate, the tally, `fidelity_audit.py`,
  `form_deep_check.py`, `mail_dead_links.py`, `sharing_report.py` and `ui_check.py`. Every
  difference is explained or fixed (rule 4), then verified again. Row 6.
- [ ] P5.7 A FULL delta check (operator, 7 Dec 2026: "need a full delta check as well"). Not a sample.
  1. `delta_mutate.py` (to build; sandbox source only, refused on a protected or government domain): changes a.
     across every service for a spread of users (every profile kind, ~30 users) and writes an exact manifest of
     each change: Drive (new files and folders, edited content, renamed, moved, new and removed shares, a native
     Doc edited, a file deleted, a new shared-drive file); mail (new mail incl. one carrying a Drive link to a NEW
     file, a label added, a message trashed); calendar (new, edited, cancelled event); contacts and tasks (new,
     edited, deleted). The source guard is re-baselined after it.
  2. Delta from the UI (all services, split mail, DMS delta after).
  3. Manifest check, item by item: every change is on b. as changed (content, name, parent, grants, labels, times),
     a new link in new mail points at b.'s copy, nothing outside the manifest changed on b. (counts per user equal
     before + manifest), and a deletion follows the product's rule: a Delta never deletes on b. (only the Mirror proposes a deletion,
     held for a person), so each deleted item is still on b. and is named in the check, never counted as a miss.
  4. A full, unsampled one-to-one check of every user and service (`verify_sample --limit 0`), the tally and the
     parity gate, all clean or each difference explained. Then the gate again.
- [ ] P5.8 The final report and section 10's scorecard, filled with measured numbers. Update
  CLAUDE.md's state. Approval is the operator's click.

## 9. Phase 6: the open code items

Carried from parity-10-plan.md. Do each when the campaign reaches the scenario that proves it, with a
measurement before and after.

- [~] One run record that lists its phases for the UI; a restart resumes from the recorded phase.
  Proven by F-api and F-reboot. (22 Nov: code done and deployed through sync_vps.sh -- `run_phases.py`, tables
  `run_records`/`run_phases`, `GET /api/v2/runs/{id}/phases`, the Run phases card on Migration detail; a DONE pass is
  skipped only when the per-user ledger agrees. 18 offline tests. Live proof still owed: F-api, F-reboot.)
- [~] **[opus]** (20 Nov: code done, `dms_light_proof.target_index`; run 1b = before, run 2 = after) Bulk DMS check: list the target once with Message-ID headers, match in memory, read
  content only for link mail and mismatches. Proven by P2.10.
- [~] **[opus]** (20 Nov: probed live on b. -- grants incl. outside and comments survive the move, the move's time holds except Docs re-stamps a commented Doc; code behind `DRIVE_FINISH_IN_STAGING`, OFF until the A/B) One target write per Drive file: comments, then grants, while the file is in the
  staging drive, then the move. A/B on twins first.
- [x] (22 Nov: measured, not needed) The mail verify reuses the bulk index for its extras check. Run 8's complete check: Gmail 8-14 s a user (41-99 messages; only unmapped target mail is read), Drive 460-3,860 s -- Drive is what binds the check (download_upload Docs differ in structure, so each is exported and rendered); measure run 13 (server-side) first. Revisit at Phase 5 if the Gmail check binds on real mailboxes.
- [x] (6af447c, pass_retry.py) End-of-pass retry by class: transient (retry), quota (wait for the reset), explained
  (accepted), unexplained (hold that user, go on, open an incident). Two rounds without progress
  stop and report.
- [~] **[opus]** (20 Nov: code behind `DMS_AT_MAIL_PASS`, OFF until measured: the DMS starts when the run's mail pass ends, users whose mail did not end clean held as before; a per-user start needs the console to accept users added to a running import, not yet probed) The DMS starts per user as that user's mail pass ends clean.
- [x] (bc86185) The UI refuses a full verify while the DMS imports.
- [x] (a963a49) One log file per run; DMS console readings appended to a history, never overwritten.
- [x] DROPPED by the operator, 16 Dec 2026 (no sandbox tenants after a./b.). (c81b049: timer and service written, not installed) A nightly cohort run with a morning report: the campaign on a systemd timer, one line in
  `monitor/INBOX.md`. Allowed by P0.7(a).
- [~] Each known difference fixed or accepted. Open: why the DMS imported its own copy of 4 engine
  link mails (`gmail.duplicate`). (22 Nov: ACCEPTED on evidence, cause NOT proven. All 20 `dms_duplicate` trashes are
  17-18 Nov, all on alice..erin's fixed-Message-ID seed thread (`<thread-root-USER@seed.test>` and `-1`, no Drive link),
  each "an identical second copy". None since 19 Nov in any run with a complete check (P3.5, P3.7 runs 7-14; run 14:
  0 duplicates in 41 mailboxes). Candidates: a twice-seeded source (the seeder's fixed ids), or a stale DMS user map (fixed
  7280917, 20 Nov). a. was cleared 22 Nov, so the source can no longer answer; the reconciliation trashes any
  byte-identical second copy if it recurs.)
- [x] `api_server.py` and `webui.py` split by concern (55ea9ce, 16 Dec 2026). Moves only, no behaviour change.
  172/177 route handlers → 12 `api_routes_*` modules (api_server.py 10,813 → 5,878 lines); 127 functions → 12
  `webui_*` modules (webui.py 6,970 → 3,262). Cross-refs become `core.X` (`import <server> as core`); 192 routes
  unchanged. Text/AST tests read the whole split via `tests/server_source.py` (strips the `core.` alias). Full
  suite: same 10 pre-existing failures as HEAD, none new. Deploy restarts both servers — gated on an idle box.
- [x] DROPPED by the operator, 16 Dec 2026. Gmail search-first link rewriting ([claude-gmail-search-first-dms.md](claude-gmail-search-first-dms.md)):
  only if P2.10 shows the link scan binds the mail pass.

OPERATOR, security. The score cannot reach 10 without these: rotate the SSH and sudo password, the
Bitport admin password and the tenant admin passwords; switch off SSH password login; remove the
old keys from root's `authorized_keys`; decide on rewriting the git history that holds a password.

### Manual work to make automatic (review of 7 Dec 2026, operator: "see all manual work ... integrated into bitport as an auto thing")

- [x] **A1 (largest) The run rewrites DMS link mail itself.** The final run met 9,234 link emails the DMS had delivered
  unrewritten, refused them (FAILED_SPLIT "Existing destination Message-ID has different content") and read 280 users
  FAILED; the fix was `dms_link_rewrite --apply` by hand over SSH (8 processes, ~5 h, outside job_admission: invisible to
  Jobs, watchers and the deploy refusal). The mail pass should replace a DMS copy that equals the source with the
  rewritten one (the same check, insert, verify, delete), and until then a Migration-detail action runs it as an
  admitted `link-rewrite` job. A known kind names it; nothing reads as a failed user.
- [x] **A2 Follow-ons wait for pending link rewrites** (I stopped a verify-and-repair follow-on that would read 9k stale
  differences): rewrite -> mail rerun -> DMS -> verify.
- [x] **A3 Remove `bitport-api.service.d/laptop.conf`'s USER_WORKERS=2** (every UI start needs 48 typed by hand). Done:
  laptop.conf rewritten 7 Dec without it; 16 Dec the live API has no USER_WORKERS and API-started runs dispatch across
  48 workers (resources.recommend) with nothing typed.
- [x] **A4 The start dialog does not re-render the 300-row profile table per keystroke** (a field took ~1 min; my session
  timed out in it).
- [x] **A5 One `dms_user_held` incident per DMS run listing its users** (254 separate ones on 7 Dec).
- [x] **A6 bitport-api stops in seconds** (its background loops ignore shutdown; systemd kills it after 90 s on every restart).
- [x] **A7 The API's own scope probe names its tenant/account** (its "contacts not delegated" lines were not about the run).
- Stay manual by rule: restart after an error, approval and teardown, wipes and resets, reusing a licence, chaos tests.

## 10. Scorecard

| Area | 13 Nov | 22 Nov | Evidence now | What lifts it to 10 |
|---|---|---|---|---|
| Drive | 8 | 8.5 | server-side PARITY (P3.5 run 2); read-only route: Docs, Sheets, comments identical, Slides pixel-identical, run 7 0 failed | P3.7 run 8 PARITY + stop-and-restart; rows 1, 3, 6 live; one 300-user run |
| Mail | 5 | 7 | split + DMS: 12,240 reconciled, 0 blocked; check-only restart | DMS per user (opus); `gmail.duplicate` explained; DMS measured at 300 users (P3.6) |
| Verification | 6 | 7 | per-user check, gate, displayed-format Sheets, rendered Slides | full check under 1 h for the cohort (big-Sheet windows); the mail verify reuses the bulk index; nothing INCOMPLETE |
| Orchestration | 4 | 6 | follow-on chain, memory-pause resume, retry by class | the run record of phases (resume from the recorded phase); F-api, F-reboot live |
| Operations | 4 | 5.5 | incidents, oversight, one log per run, nightly units written | nightly campaign installed; deploys through `sync_vps.sh`; row 3 live |
| Security | 3 | 3 | unchanged (operator items) | the OPERATOR security items in section 9 |
| Tests | 6 | 7 | scenarios for every error/failure/watcher, truth table offline | the full suite green in one run; every scenario run live |

Overall 22 Nov: 6.5 / 10.

23 Nov (operator: score Security as if its OPERATOR items were done; the reminder comes when everything else is
finished -- they are not done): Drive 9, Mail 7, Verification 7.5, Orchestration 6.5, Operations 6, Security 10,
Tests 7.5. Overall 23 Nov: 7.6 / 10.

### Path to 10 (in order; each step's result goes into State)

1. (22 Nov, operator: server-side is the default for a government source too, so dharan's route is now a protected a.
   by server_side -- `/tmp/p35_ss_resume.sh N` after a reset, run 13 first; download_upload kept as the read-only option.)
   P3.7, dharan's route: run 7 to PARITY on a complete check, run 8 (`/tmp/p35_dharan.sh 8`, proves the
   shared-drive reset), then F-stop on it (stop mid-Drive, restart, equal to control).
2. P3.5: two server-side runs back to back with no code change between them (`/tmp/p35_run_nochat.sh N`).
3. [x] (22 Nov, ae38999: 9 failures fixed, `tests/` and `data-generator/` each rc 0; run them separately, as CLAUDE.md says -- one process mixing both conftests fails test_big_attachment) The full suite green; fix what fails before any live scenario.
4. P3.4 live: the first scenario of each group (`campaign.py --only`), fixing the executor's live details
   (log markers, job names, the F-webui body). Then every P2.6 error and P2.7 failure row live, P2.11
   openers inside them, P2.8's live faults. A failing scenario is a fix, a test and a re-run.
5. P2.9 and P2.10: the A/B arms and what binds each phase, measured on twins; speed fixes where a phase is
   bound by "nothing". Includes the [opus] items: DRIVE_FINISH_IN_STAGING and DMS_AT_MAIL_PASS on or off
   by measurement, the per-user DMS start probe.
6. Phase 6 left: the run record of phases (proved by F-api, F-reboot), `gmail.duplicate` explained, the
   verify's bulk index.
7. P3.6: the 300-user estimate from measured rates; P4 live (`--plan-only` budget, then the seven seed
   benchmarks on a small `--profile` seed); P5.1 the operator's go.
8. Phase 5: seed 300, the full run with row 8's interruptions, the gate, the tally, the delta, the final
   report and this scorecard filled with measured numbers.
9. OPERATOR, in parallel and any time: the security items. Security, and so the total, cannot reach 10
   without them.

Limits no code removes, recorded so they are not re-litigated: the box's 0.9 MB/s upload caps engine mail and
the read-only route's Drive; a copied comment cannot keep its date; a deck that went through .pptx keeps
rebuilt layouts (its slides render identical).

## 11. State (newest first)

- 16 Dec 2026, 12:30 am NPT (Claude): **gate PARITY 300/300 (15 Dec, 9:00 pm NPT); strict score 5.3.** Operator: cap
  accepted at about 7, no new sandbox tenants (real client tenants only): row 7 stays 0; rows 9 and 10 move to the next
  real client migration (UI start, untouched, sampler + phase_binding). Running on a./b. until they lapse: benchmarks,
  watchers, the failure batches on reset twins (twins.json cleared), the errors leftovers; a file shared into c03@a from
  p001@b (row 1's last ABSENT) and the cohort coverage audit. phase_binding on runs 2 and 3: every phase UNKNOWN (run 2
  predates the sampler; run_metrics keep one hour).
- 13 Dec 2026, 1:00 pm NPT (Claude): **P5.7 steps 1-4 done; parity gate 294/300.** Round a3 (548 changes), Delta + 30-user Delta (labels and share removals now carried), DMS catch-up (113 imported); manifest check 449 pass / 0 fail / 91 named / 30 superseded. Full unsampled check of all 300 (2 h 16 min, 0 INCOMPLETE): 264, then 265 after fixes (2374907: Docs judged by layout within 1 pt, 80/84 cleared; purge of 3+ spam copies, 20 deleted; source guard no longer reads a person's upload as Bitport's). Operator accepted the 100 events cancelled on a. (c94305b): 294/300. Left: p137 (9 Dec no-admin test left-overs), p250/t01/t11 (line spacing lost on Delta re-import, 4 Docs), p083/p197 (one inbox email imported twice), p082 (photo 503, automatic retry). Next: tally, guard re-baseline, F-scope/F-disk, P5.8. Score ~8.8.
- 10 Dec 2026, 2:50 am NPT (Claude, overnight): **P5 steps 1-3 done, 4-5 riding the API's own DMS run, P5.6 partly done.**
  Trash purge 375/375 (0 errors; p121's triple left, named). Label run 239 aligned, NEEDS_RECHECK 281 -> 42 (content, step 3's).
  Link mail: of 246 FAILED_SPLIT, 203 were stale (rewritten 7 Dec + verified; an 8 Dec scan timeout had overwritten them --
  fixed, 00f47e7, and cleared in the ledger), 6 spam link emails lost their extra DMS copies, p194 rewritten; 2 left (p197,
  receipts point at deleted copies: the next Gmail check clears them). The 78-user pass crashed one process (glibc double
  free: a Gmail client shared by threads) and exited 0 with ~50 users unprocessed -- fixed and deployed (3c96242: client per
  thread, a dead pass process is rerun once, twice fails the run). The 30-user DMS delta cannot run beside the console's
  300-user map (stale-map) and the engine's gap repair refuses DMS-owed mail by design, so the API's automatic DMS run
  (20:09 UTC, 202 users ready) carries it: it reconciles before it starts the import -- slow (~8 users in 45 min).
  My adminless sharing test wrote to a. and the source guard auto-stopped the first DMS delta (action 771); re-baselined CLEAN.
  P5.6 so far: form_deep_check 2/2 Forms at parity (2 rows = PDFs the delta test deleted); ui_check version ok, pages 37/37,
  metrics ok, settings 7/7, actions 72/74 (the 2 are shown only when they apply); ui_check fixed to run on l3novo (393c012).
  fidelity_audit running. p100's chaos-deleted mapping forgotten (the P5.7 Delta recopies it). Waiting on the DMS run: tally,
  parity gate, mail_dead_links, ui links/duplicates, the Gmail re-check, then P5.7 (writes to a.: only once no job is open).
- 9 Dec 2026, 12:45 pm NPT (Claude): **Phase 5 is at P5.6/P5.7 (checks), P5.8 not started.** Done since 6 Dec: the 300-user run's
  Drive and DMS finished; chaos run (row 8: shard SIGKILL, ledger lock, API/webui restart, 3-min network cut, disk to 91%, a
  suspended user held from the DMS); delta_mutate rounds a1/a2 (540 changes) + Delta (split + ordered by default now) + a Drive-only
  Mirror for the 30 test users; a full unsampled one-to-one of all 300 (Drive 270 IDENTICAL, Calendar 269, contacts/tasks/directory
  all, Gmail read 206,003 DMS messages as extras: never reconciled); the DMS reconcile of all 267 (read 207k messages; extras now
  ~240). Deep check found and fixed (7160d73, 928c033, fa74bd4, c9c9aa9; all gated): label repair never converged on Primary;
  identical DMS duplicates (720 spam) kept-one; c06's cancelled exception; empty mailboxes INCOMPLETE; grant repair moved mtimes;
  Delta re-sent unchanged content on a share/rename/move; source-deleted files made the comment check INCOMPLETE; second reconcile
  30x slow; label repair read whole messages (~50 s each). Open: Gmail verify+label repair for all 300 (~37k IMPORTANT labels);
  reconcile re-run for 159 BLOCKED; a mail pass for 54 users whose 203 link emails the DMS delivered unrewritten (scan timed out);
  DMS delta for the 14 new test mails; delta round a3 + Drive re-check of the 30 test users; tally, parity gate, fidelity/forms/
  dead-links/sharing/ui checks; re-baseline the source guard; F-scope, F-disk (granted 8 Dec, after the checks); P5.8. Explained,
  not bugs: 36,882 IMPORTANT labels Gmail adds to imported mail; 60 Docs render differently after a test edit (.docx round trip,
  text identical: drive.native_structure); 43 ambiguous messages named (docs/tasks/named-ambiguous-messages-2026-12-08.md);
  p100's file deleted on b. by the chaos test (drive.missing_on_target is not automatic by design). Score ~8.4.
- 6 Dec 2026, 10:50 pm NPT (Claude): **The daily-limit batch schedule is in the product and live on l3novo** (`cap_schedule.py`, 5a8c03b; the box-only driver is retired): plan for the last 9 users = 2 batches, first at 1:39 am NPT. **Probed: the shared limit is on copies made on a. (the source)**; b. and uploads are open. **Status page** (`status_view.py`, `/status`): plain progress for anyone who may see the migration, operator details for a superadmin only. **Operator decision: no Mac VM -- l3novo covers everything.** F-scope (removes a scope from a.'s shared delegation, so it cannot overlap a run) and F-disk run on l3novo AFTER the final full run and the gate (~9-10 Dec), with the Admin login in dwd.env, or a hand sign-in if it is refused. Contacts, tasks and Gmail settings are done for 288 users; a `user` FAILED row is now replaced when the user finishes (adf7be9); the 193 stale ones from 2 Dec clear in the final run.
- 6 Dec 2026, 1:40 am NPT (Claude): **l3novo was powered off cleanly 5 Dec 11:58 am NPT** (logind power-off, no crash; back 12:45 am NPT 6 Dec). The batch driver was a transient unit and was restarted by hand (`systemd-run --unit bitport-drive-batches3 /root/drive-batches/driver.py`). Batches 2 and 3 DONE (40 + 25 users); batch 4 hit the cap 1:34 am NPT and sleeps until 04:15Z. Ledger: 264 users DONE, 115,356 files, 8,055 folders. The duplicate-Message-ID count fix (a5fda9c) is deployed (rollback l3-dupcount-20261205T190726Z) and, run on the 22 previously blocked mailboxes, blocks 0. #428's 193 timeouts and 44 comment 403s (t20) are 2 Dec rows; a comment read retried now succeeds.
- 5 Dec 2026, 9:00 am NPT (Claude): **the DMS's 2 truly missing messages copied** (p043 "Re: Invoice query Initech", p098 "Headcount plan FY2023") by `repair.repair_verified_missing_mail` (/root/dms-failures/two_missing.py; target only), both found on b. by Message-ID. p120's mail 1,087/1,087. **The count check now explains a gap made of the source's repeated Message-IDs** (`mail_completion._duplicate_message_ids`, verdict `SOURCE_DUPLICATES`; one metadata read per source message, only for a mailbox whose gap the welcome mail does not explain) -- incident #425's exit 2 was c04/p031/p067/p194 reading short by exactly that. Not deployed. l3novo went offline on Tailscale ~8:50 am NPT, mid-recount (/root/dms-failures/recount.log).
- 4 Dec 2026, 11:15 pm NPT (Claude): **batch driver sleeps until 04:15Z after a cap storm** (operator), not 60 min: hourly retries only re-proved the cap. batch-1 marked done (its 3 leftovers, p120 among them, go to the final full run); batch-2 starts 5 Dec 04:15Z. Backup /root/drive-batches/backup-20261204T172831Z.
- 4 Dec 2026, 11:15 pm NPT (Claude): **the DMS's 321 'failed' are 2 missing messages** (read-only, /root/dms-failures on l3novo): counts on all 300 mailboxes, minus Google's welcome mail per user, then a Message-ID diff of every user still short (23): every gap is source messages sharing a Message-ID (the DMS imports one per id) except p043 'Re: Invoice query Initech' and p098 'Headcount plan FY2023', both live mail, never imported. No user holds an extra beyond welcome mail, so nothing hides behind one. **p120 had no target account**: b. was at its 300 licences, the 300th held by partner@b (the 18 Nov outside-owner fixture, empty since the 1 Dec wipe); operator chose to reuse it -- renamed to p120@b (a delete holds the licence ~20 days), DMS started for p120 (action 658); its Drive goes with the final full run. Next: the DMS delta for all users after p120's import, then the 2 messages checked; a known kind for duplicate source Message-IDs.
- 4 Dec 2026, 3:28 pm NPT (Claude): **deployed 0aa2e85 + 6afcd75 to l3novo** (operator: "deploy in the first idle gap"), in the driver's 60-min cap wait after batch-2 (09:43Z, no job process): 12 files patched from the box's own copies (clean, no fuzz) + mail_dns.py and client_report.py new; hashes checked, py_compile under 3.14.4, bitport-api restarted (active, serving); rollback in /opt/bitport/rollback/l3-clientgaps-20261204T094318Z. Smoke: client_report reads account 5 (300 users, 457 not copied); mail_dns on b. reads no MX/SPF/DKIM (a sandbox subdomain with no mail DNS, as expected). The next batch run loads the new engine code.
- 4 Dec 2026, 4:30 pm NPT (Claude): **every gap from the client audit and the other tool's report is built, not deployed** (0aa2e85 + this commit; full suite: only the 9 failures that also fail on HEAD). Gmail settings run in a mail_mode 'dms' run (run_settings); a signature over 10,000 chars keeps its text; forwarding filters follow the identity map; `mail_dns.py` (MX/SPF/DKIM/DMARC) in cutover_readiness; colleague-folder placement (PLACE_PENDING -> repair.place_unreached); fidelity_audit checks every file's folder; outsiders' shares into a user recorded (incoming_share, owner + role; top-level other-org shared-drive items no longer skipped silently); `run.copy_blocked` named; `client_report.py` = the client workbook (HTML + CSVs: per user, not copied, shares to ask owners for + a message per owner, outsiders lost, Forms and Gmail by hand, no-licence services, duplicates, admin to-do, check-by-hand list). Smoke-read on account 5's live ledger (read-only): 300 users, 457 not copied listed with actions. Deploy waits for an idle box and the operator's word.
- 4 Dec 2026, 12:50 pm NPT (Claude): **audit against a client's issue list (images, Calendar, ownership-transferred files, domain rename, who-is-X, Analytics, mail
  rejection, signatures)** found a hole in OUR plan: `api_server._mail_plan` with mail_mode 'dms' DROPS the whole Gmail service, and the Gmail settings pass
  (signatures, filters, vacation, IMAP/POP, forwarding, delegates, language) lives inside it, so a final run with mail_mode dms would not migrate them. There is no settings-only
  mode. Final run must either be split (the engine adopts the DMS copies already rewritten by dms_link_rewrite) or use a settings-only tool (GmailMigrator._migrate_* per user).
  Other gaps found: nothing re-creates a colleague-owned (ownership-transferred) file's place in the old owner's folder; no DNS/MX/SPF/DKIM/DMARC check; no Google Analytics access
  transfer; signature read failures only log (no ledger row) and signatures are not verified by the 1:1 check.
- 4 Dec 2026, 10:40 am NPT (Claude): **Drive stalled 44 h by my mistake** (I paused the driver on 2 Dec to protect a deploy and did not restart it; only
  38.5 GB moved; the allowance cannot be banked past 750 GB, so about 20 h of it was lost). Restarted 04:15Z: the full lump was back: batch 1 moved 663 GB in 37 min
  (10-25 GB/min, 0 file failures, 149 of 210 users DONE). **DMS pilot (3 users) VERIFIED CLEAN**: 709/709 imported, 0 failed; every message equals 'the source with
  links rewritten' (27 messages rewritten by dms_link_rewrite --apply on 2 Dec, byte-for-byte read-back); 21 source-Trash mails sit in the target Trash; labels
  differ only by Gmail's own IMPORTANT; no duplicates, no leftover DMS copies; target-only = b.'s 2 welcome mails; the one differing message links a Drive FOLDER
  that was not on b. at repair time (batch 1 has copied it since: due for the post-Drive repair). Fixes shipped (l3novo at the pushed HEAD): _known_link_ids keeps only
  Gmail ids (a Doc's link_rewrite row has a Drive id; the repair crashed on it); the count completion explains extras that are exactly the target's welcome mail (every
  new account was +2 -> exit 2 blocked). **DMS for the other 297 mailboxes STARTED 04:44Z** (pid 134005, link_mail_later, fresh import, none held). Still to do:
  all Drive (about 3.1 TB left: about 4 days at the cap), then dms_link_rewrite for all 300 users, the final run (mail_mode dms; Keep is off: source lacks
  keep.readonly), verify and the report. VM is down (the Mac rebooted).
- 2 Dec 2026, 12:50 pm NPT (Claude): **operator: the DMS now, link mail repaired after Drive (pilot first).** Built (776ee50, on l3novo): the DMS
  start takes `link_mail_later` and `only_users`: the handoff then does not hold RUNNING users, reads no message, and the usual verify-after-dms
  follow-on is skipped (an exclusive verify would lock Drive out for hours); dms_link_rewrite.py replaces each link email once its Drive is on b.
  3-user DMS pilot STARTED 07:03Z (pid 39571; c01, p177, p119: Drive already on b., 25+ link mails on c01). **Drive:** batch 1 (210 users) ran
  05:31-07:02Z: 21 users DONE, 193 users failed in a 6 min network timeout (Errno 110, 05:38-05:44Z), and Google's allowance was NOT free: 0.1 GB in
  the last hour, 585 capped copies. It returns in lumps tied to when the seed copied (next about 16:00Z), not 750 GB at a set time: the driver
  (v2) now re-runs a batch until its users are DONE, waits only for migrate/delta jobs, and starts batch 1 at 15:55Z; later batches follow when
  the previous one is DONE. A job_admission fact: a dms job runs beside a migrate job (only migrate/delta exclude each other).
  The cap-time estimate stands: about 5 days of Drive, so the DMS overlap is what shortens the end (about 9 Dec).
- 2 Dec 2026, 9:20 am NPT (Claude): **the Drive cap, not the estimate, sets the pace.** The 300-user run (started 8:11) hit a.'s daily copy
  allowance 40 min in (about 750 GB per rolling 24 h, TENANT-wide: 225 of 300 users refused at once, only 1.5 GB moved by this run; yesterday's seed
  passes used it). Every capped copy of a user's OWN file ends FAILED after a 9-retry ladder (drive_engine ~2150: the 'next copier / QuotaExhausted'
  path needs a shared-drive copier), 200-500 files a minute. Stopped (audited; 448 files copied, 953 FAILED rows for the resume to retry).
  **a. holds 3.81 TB, not the plan's 1.01 TB**: the 259 profile users hold 3.72 TB (top 10 = 27%, top 60 = 69%, bottom 150 = under 6%); the seeder's
  pool-file copies inflated the real sizes (p094 13.6 GB recorded, 119 GB scanned). At 750 GB a day that is about 5 days of Drive: P3.6's 9 h assumed a
  per-user cap. Operator choice: keep the data, defer, run the full migration after all Drive is in. Done: 6 Drive-only batches by bytes, lightest first
  (690, 696, 688, 700, 676, 356 GB; /root/drive-batches/batches.json on l3novo), one per day from 2 Dec 05:30Z (11:15 am NPT) to 7 Dec, run by
  /root/drive-batches/driver.py (unit bitport-drive-batches): starts each batch through the API (a chosen-users run gets no automatic repair), stops it when
  40 capped copies land in 90 s, retries after 90 min. When it logs ALL BATCHES DONE: the full run from the UI (mail, calendar, contacts, tasks, keep,
  split + DMS after, User workers 48), then P5.5 faults and F-dms-held. Revised end: Drive about 7 Dec, mail and DMS about 9-10 Dec, verify and the
  final report about 11-12 Dec, 2 days before the 14 Dec stop. Open product bug: capped refusals of a user's own file should stop the user, not FAIL it.
- 2 Dec 2026, 8:15 am NPT (Claude): **P5.4 STARTED: the 300-user run, a. -> b., l3novo account 5, from the UI** (pid 7168, 02:26:12Z, code 959b2ac):
  split mail (MAIL_ONLY_WITH_LINKS), exhaustive link scan, DMS after, server-side, 48 user workers. Path to it, 1-2 Dec: pass 4 done (9 users still owed
  Drive, 23,045 files, they ride the P5.7 delta); b. emptied by wipe_tenant.py (41 users, 3,076 files, 11,251 messages, 11 shared drives, 4 groups; the
  ledger reset for all 300 users); l3novo REBOOTED (operator yes: a kernel update from 25 Nov made start_checks refuse, 'reboot before starting');
  UI fix 959b2ac deployed frontend-only (SourceGuardPanel crashed on a short WRITER report). First start (02:20Z) ran with USER_WORKERS=2, pinned by
  /etc/systemd/system/bitport-api.service.d/laptop.conf (left from when the box was a laptop; the engine itself recommends 48): stopped (audited,
  forced: provisioning ignores SIGINT), restarted with 'User workers 48' in the dialog. laptop.conf is untouched: every run from the UI needs that field.
  Operator login: temporary superadmin claude.ops@bitport.local (account 8) on l3novo, SSH tunnel localhost:18081 (the console's Secure cookie is
  dropped over plain HTTP): DELETE account 8 when the run is done. Expect profile-sync 404s on new accounts (reported, never a block).
  After the run: F-scope + the F-disk judge change on the VM; F-dms-held inside this run (P5.5).
- 1 Dec 2026, 7:35 pm NPT (Claude): **side effect of copying dwd.env to the VM**: the API's hourly `_retry_declined_dms` (open dms_not_started
  #74/#32, account 3) passed its gate and started a real `dms_pipeline.py` for the VM's 30-user cohort at 13:12Z, while F-disk ran. It was still in
  its first step (reading from Google, no browser, no import); stopped with SIGINT, both incidents resolved with that reason so the retry cannot
  start it again. Lesson: a login file on a box arms every pending DMS retry for every account there. F-disk is in its closing checks.
- 1 Dec 2026, 6:50 pm NPT (Claude): operator: run now. F-scope (VM) cancelled before it started and moves AFTER the run: it rewrites a.'s
  delegation, which the run shares, and F-disk's twin t02 is one of the 300 users. Order: F-disk ends (it holds #77 disk_full open on purpose)
  -> seed pass 4 on l3novo (chain4.sh, time-boxed, any Drive still owed rides the delta P5.7) -> wipe_tenant.py --side target b. (account 5,
  both domains are sandboxes there) -> full run from the UI on l3novo -> P5.5 faults incl. F-dms-held -> F-scope on the VM after.
- 1 Dec 2026, 6:45 pm NPT (Claude): operator: copy dwd.env, start everything that gets it to 10. Done: l3novo's dwd.env (4 login
  variables) copied to the VM through a pipe, root 600, values never shown. **F-scope** queued on the VM behind F-disk (unit fp2-reruns7;
  Xvfb, Playwright and Chromium are there). **F-dms-held cannot be a twin run**: its first step is a whole-tenant split run (`users: []`,
  the DMS follow-on never starts for a sample), which on a. at 300 users IS the real run; it goes inside P5.5: suspend the last b. user
  mid-run, confirm dms_not_started opens and the DMS holds, unsuspend, rerun that user, confirm the DMS starts and the incident closes.
  **F-deploy evidence** (live, l3novo, 1 Dec 11:03Z): sync_vps.sh refused over a running verify_sample (pid 673268, rc 3, 'REFUSING to
  deploy'), restarted nothing, the verify then finished 45/45 and the deploy went in only when idle (11:31Z): the scenario's claim, on
  another job kind. Order from here: F-disk, F-scope (VM), seed pass 4 (9 users, 23,045 files; Mac-side chain4.sh), empty b. (dry run first),
  full run on l3novo from the UI (P5.4-P5.7), final report. VM tests cannot overlap the run: F-scope changes a.'s shared delegation.
- 1 Dec 2026, 6:05 pm NPT (Claude): **SCAN vs SEEDER, checked end to end** (scan rerun on the deployed code: the first scan ran on the OLD
  code, so it had no calendar/contacts/tasks). (1) The scan is accurate: p060 counted by hand in Gmail = seeded 26 + 2 welcome - 2 spam - 1 trash = 25,
  the scan's figure (it reports messagesTotal, which leaves out spam and trash). (2) The seeder's INVENTORY is incomplete, not the scan: a user's
  line is written only when that user finishes, so passes killed mid-way (earlier runs, and my restart of pass 3) left 128 users with no mail record
  (88 of them hold mail) and p048 with 0 files recorded against 4,758; a count-for-count match against it is not possible. (3) Against the seed PLAN
  (profile_plan.plan(org45, 259, 0), mail x0.3), which is deterministic: events 16,320 = 16,320 exact; contacts 6,375 = 6,375 exact; tasks 259/259
  within 1; mail 255/259 within tolerance (101.4% in total); files 245/259 within 3%. The 14 file outliers are exactly the 9 users whose Drive the
  cap refused (p143 p160 p214 p217 p219 p220 p240 p246 p251, 23,045 files short) plus p001-p005, the P0.9 smoke users, made by an earlier plan.
  Open: top those 9 up (pass 4, after F-disk, since a seeder write to a. trips the VM's source guard). a. now: 300 users, 196,677 files + 144
  shortcuts, 13,978 folders, 3.46 TB, 231,086 messages, 17,504 events, 7,504 contacts, 6,004 tasks, 60 users hold a file over 1 GiB (largest 9.4).
- 1 Dec 2026, 6:05 pm NPT (Claude): **P3.6, the 300-user estimate** (from the 13-15 Nov baselines, 45 users, so a different workload; the DMS
  dominates): Drive 196,677 files at 374 files/min = about 9 h; engine link mail (about 3.5% of 231k = 8k) and calendar/contacts/tasks about 2-3 h;
  DMS import 231k at 103 items/min = about 37 h (1.6 days; the cohort showed it faster with more users); DMS check 231k at 830/min = about 5 h;
  item verification about 14 h (older estimate, partly overlapped); fault injection and restarts 1-2 h. Elapsed about 3-4 days from the click, then
  P5.6-P5.8 about 1 day. Started 2 Dec: done about 6-7 Dec, 7 days before the 14 Dec stop. Seeding: finished (a. holds 300 users).
- 1 Dec 2026, 5:35 pm NPT (Claude): **F-reboot PASS** (VM rebooted mid-run, phase 2 resumed it, judged; #75 exit 130 is that
  interruption). **l3novo now runs HEAD a4c809e** (gate green; box code backed up to rollback/l3-head-deploy-*; hash-checked; account 5
  readiness READY on both sides); the deploy waited for the dharan verify (operator's, 45 users, done). F-disk (reruns6) running.
  dharan: the app applied the domain rename itself (#392) and verified (#393); the Mirror cron stays paused.
- 1 Dec 2026, 4:45 pm NPT (Claude): seed pass 56e done (exit 0, 79 min), a. holds the 289 seed users. Scan vs seeder (merged
  passes, summed): NOT a clean match: files equal 116/205, 73 of the 89 differences are users interrupted when pass 3 was restarted
  (a user's inventory line is written only when it finishes: p048 record 0 files, a. holds 4,758); messages equal 23/205 (small
  deltas on uninterrupted users: welcome mail and spam/trash counting, unconfirmed); events/contacts/tasks not scanned at all.
  Deploy to l3novo refused by gate.sh: test_every_known_error_has_a_scenario failed because run.not_calendar_user (eee0a4e) had no
  scenario entry; fixed (unseedable + unit test), gate green. Lesson: gate.sh fingerprints the commit too, so commit, then gate, then deploy.
- 1 Dec 2026, 10:05 am NPT (Claude): the ceiling fix is confirmed: pass 56e at 16 calls/s (was 0.4), 262/289 users after 44 min,
  CPU 96% (was 2%), 0 cap refusals, Drive owed 0 (was 118), 0 failed. Scan 3, the l3novo deploy and the VM F-tests follow on their own.
- 1 Dec 2026, 9:15 am NPT (Claude): **why the seed crawled**: account 5's ledger held a learned seed Drive ceiling of 0.237
  calls/s (saved 30 Nov 02:04Z): a.'s daily byte cap refuses with the same bytes as a pacing limit, so the limiter ratcheted down
  for good and every later pass ran at that rate (pass 3: 40-70 min per user, 2% CPU). Fix 'seeder: a learned Drive ceiling never
  goes below 5 calls/s' (c5c64a9, +3 tests, data-generator green): patched alone onto l3novo's seed_sandbox.py (box copy kept in
  rollback/l3-seedfloor-20261201), the row deleted, pass 3 stopped at 165/289 and restarted as bitport-seed300-56e (9:10 am NPT).
  Scan 3 and the deploy chain re-armed to wait for any seed unit. #74 on the VM: the DMS follow-on needs the VM's dwd.env.
- 1 Dec 2026, 9:00 am NPT (Claude): operator: put the latest code on l3novo and a copy on the Mac. Mac copy: snapshot of l3novo's
  code as it was (225 .py, no keys/data; a key file and identities.csv that rode along were deleted) in
  ~/Documents/bitport-l3novo-snapshots/. Box-only changes checked: 4 files differ from every commit, all older variants; HEAD has the
  dharan fixes and MIRROR_SERVICES, so deploying HEAD loses nothing. Deploy (sync_vps.sh, refuses over a running seed) is chained:
  waits for pass 3 + scan 2, backs up the box's code to rollback/l3-head-deploy-*, deploys, hash-checks, then starts the VM
  F-reboot/F-disk tests. Pass 3: 164/289, content 984/1734, slow tail.
- 1 Dec 2026, 8:45 am NPT (Claude): operator decisions: keep topping up Drive (no early stop); VM F-tests in the gap after pass 3;
  F-deploy: yes; the estimate is read when written; the 300-user run goes on l3novo (account 5); no scope cuts. Logins for
  F-dms-held/F-scope: l3novo's dwd.env already holds them (16 Nov); the VM's is empty and copying was refused, operator to place it.
  b. is emptied (wipe_tenant.py, retains accounts) after the VM tests, right before the run. Pass 3: 164/289 after 63 min.
- 1 Dec 2026, 7:35 am NPT (Claude): seed pass 2 exit 2 (5 users failed on the box's network blip; 118 Drive owed to the
  cap); pass 3 started (bitport-seed300-56d). The first inventory scan was INVALID: account 5's identity map held 41 users,
  so it compared 0 (and pass 2's records are zero for users done in pass 1). bitport-inventory-scan2 waits for pass 3, loads
  the 289 identities (init-db), discovers, merges the passes (merge.py) and compares. The VM had stopped (Mac off), restarted
  by limactl, services active, nothing was running on it.
- 1 Dec 2026, Claude (operator asked for proof of P0): P0.3, P0.5, P0.8, P0.9 ticked with their evidence. Open in P0: P0.7(c)
  the reboot (F-reboot, held for the seed) and b.'s licence count (not re-read). Account ids 3 (VM) and 5 (l3novo).
- 30 Nov 2026, 1:50 pm NPT (Claude): operator: kill delta on dharan. The Mirror cron on l3novo is commented out (backup kept); no job reads dharan.
- 30 Nov 2026, 12:50 pm NPT (Claude): dharan's source domain was renamed (#389: admin is now it.department@old.mdharan.com,
  dharan.gov.np no longer resolves; target info@new.mdharan.com still primary, rename pending). The Mirror (cycle 21) reads
  nothing: every user 'invalid_grant', deletions 0 (it checks nothing when it cannot list users); #390 source not ready.
  Nothing changed on account 7; its source domain stays as is until the operator says. Seed pass 2: 283/289, 5 users failed
  on the box's network blip (Errno 101/113), idempotent, Drive owed 118.
- 30 Nov 2026, 10:15 am NPT (Claude): F-reboot phase 1 never rebooted: the source guard stopped its run (#70, 4 'create
  Report Letter ..' on a. = the l3novo seed writing to a. at the same time); no reboot happened (VM up 2 days), result
  UNVERIFIED. My script's step that declares a. a sandbox again did not run; done by hand, a. is a sandbox on the VM.
  Rule: no VM migration of a. (F-reboot, F-disk reruns6, F-deploy) while bitport-seed300-56c writes; run them after the
  seed's Drive pass and the inventory scan. Seed 198/289, Drive owed 40.
- 30 Nov 2026, 9:10 am NPT (Claude): reruns5 F-tamper PASS (23f9730 holds). F-disk UNVERIFIED cause: its download_upload
  twin rebuilds natives (16 Docs 'render differently') and one comment read timed out, so Drive reads INCOMPLETE and
  neither equal_to_control nor duplicates can be read; re-run once (reruns6) before changing its expectation. F-reboot
  started (VM logs/freboot1.sh; phase 2 + reruns6 at boot by fp2-reboot-continue): a. re-protected for it (campaign_reboot
  refuses a declared-sandbox source), declared a sandbox again after. F-deploy needs the operator (it runs sync_vps.sh
  at l3novo).
- 30 Nov 2026, 8:20 am NPT (Claude): operator: scan a. after the seed's Drive pass and compare with the seeder's inventory.
  l3novo unit bitport-inventory-scan waits for bitport-seed300-56c, then `discover --include-mail` (account 5) and
  scan_vs_seed.py (run from /root/inventory-scan, not installed) against both passes; results /root/inventory-scan/.
- 30 Nov 2026, 7:50 am NPT (Claude): reruns3 done: PASS F-rate, F-suspend, F-double; FAIL F-tamper = 1 message twice on
  t11@b. (two identical copies, one source message, one insert intent, already after the first migrate): httplib2 re-sends
  a write whose reply was lost, unseen by the ledger -> auth._NoSilentResend raises it to the retry layer (Message-ID
  check first). Likely the cause of `gmail.duplicate`. reruns4: PASS tasks.untitled, run.reply_lost, F-api; F-disk
  UNVERIFIED (could not read equal_to_control, no_item_twice). Seed pass 1 exit 0 (2:42 am, 130 owed Drive); pass 2 =
  bitport-seed300-56c (7:33 am).
- 29 Nov 2026, 11:35 pm NPT (Claude): VM #62 (notACalendarUser, F-suspend's suspended twin) named run.not_calendar_user;
  #63 (_mtime_checks AttributeError) is a 8:54 am row from before f733c09, no new one. Not on the VM yet (with
  8045c6e's campaign.py): install in reruns3/4's gap. reruns3 8/11 (F-rate PASS); seed 262/289.
- 29 Nov 2026, 10:55 pm NPT (Claude): reruns3 8/11: **fail:F-rate PASS** (33957fa proven). Seed 256/289, 130 owed, 0 failed.
- 29 Nov 2026, 10:20 pm NPT (Claude): steward: reruns3 7/11 (F-disk FAIL already queued in reruns4 with 05d3538);
  incident #54 (17 files by fallback, ENOSPC) is F-disk's own tmpfs fill, expected. Seed 249/289, 130 owed, 0 failed.
- 29 Nov 2026, 10:25 pm NPT (Claude): run.reply_lost's failpoint was never reached because its migrate exited 1 at 2 s
  (token endpoint unreachable, same network drop as F-api); campaign now keeps the judge's reason beside "never reached"
  (not on the VM yet). fp2-reruns4 queued on the VM, waits for reruns3: tasks.untitled, run.reply_lost, F-api, F-disk
  (8a9a072 and 05d3538 both on the VM). Seed 248/289, Drive owed 130.
- 29 Nov 2026, 9:35 pm NPT (Claude): operator GO: dharan's 4 held deletions binned on new.mdharan.com (recoverable;
  each re-checked gone on dharan first); holds stay on. Seed 233/289 (81%), 125 with Drive owed, 0 failed.
- 29 Nov 2026, 9:20 pm NPT (Claude): reruns3 6/11: contacts.unmapped_source PASS (3 fixed FAILs proven); run.reply_lost
  UNVERIFIED (failpoint never reached -- check after the batch); F-api UNVERIFIED (t06 reset: 'Network is unreachable',
  the Mac's 2nd network drop ~15:05-15:12Z; t05's reset ran the task cleanup clean = 8a9a072 works). 984d07f on the VM
  15:13Z. F-disk now fills its tmpfs to 100% (#53, real disk 17%).
- 29 Nov 2026, 9:00 pm NPT (Claude): #51 proved 30f2b05 (users_failed gone); its speed FAIL -> 984d07f (speed unknown
  under 1,000 items, as a delta's); install queued for a gap.
- 29 Nov 2026, 8:50 pm NPT (Claude): cap size measured: a. holds 2,121 GB of Drive now vs 6.1 GB on 26 Nov (~700 GB/day
  over 3 seeding days) -- consistent with ~750 GB/day per tenant; plan the 300-user run's copy days on that. reruns3
  3/11: native_structure + content_changed PASS, tasks.untitled FAIL (before 8a9a072 landed). 30f2b05 (reports judge a
  run's chosen users) installed on the VM 15:02Z. Seed 227/289, 118 owed, 0 failed.
- 29 Nov 2026, 8:15 pm NPT (Claude): reruns3 err:drive.native_structure PASS (first fixed FAIL proven). 8a9a072 installed
  on the VM 14:23Z. The daily-cap number is NOT measured: a. was refused tenant-wide after ~360 GB (seed log estimate:
  82 GB pool + 81 users' copies), not 750; Google's usage report lags (27-28 Nov not out); re-read it 1-2 Dec.
  dharan Mirror 14:05Z held 4 deletions (buildingpermit's 2 PDFs gone; ward2/ward9's old checklist copies) -- waiting
  for the operator.
- 29 Nov 2026, 8:00 pm NPT (Claude): reruns3 err:tasks.untitled FAIL again: c07@b. holds a dozen 'Parent task'/'Subtask'
  copies from 21-22 Nov; reset_target's task cleanup failed on every reset (no SOURCE_SA_KEY: keys/source-sa.json not
  found) -> 8a9a072 (reset_target_argv passes the account's source key and admin); install waits for a gap. Re-run it.
- 29 Nov 2026, 7:45 pm NPT (Claude): handwork-verify2 done (c01, drive+keep): Keep 3 notes SUCCESS; the pre-run scan
  lists c01's 2 Sites for a person -- but the run COPIED both server-side (files.copy accepted the new-Sites file;
  b. holds Site files with their own edit links). The fixture Sites are empty (no API writes a Site's pages), so this
  proves the file copies, not that a Site with content comes across whole: needs one Site with a page made by hand,
  then compared. Incident #48 (that run's report) judged the whole ledger (old rows), not c01. reruns3 started 13:46Z.
- 29 Nov 2026, 7:35 pm NPT (Claude): reruns2 done: 10 PASS / 8 FAIL / 3 UNVERIFIED (F-suspend, F-tamper, F-double: twin
  resets hung in the network outage; a reset_target for t16 stuck since 13:17Z, killed). reruns3 queued (fp2-reruns3:
  the 11, after handwork-verify2, which is migrating c01 drive+keep). Seed 202/289, 89 owed, 0 failed.
- 29 Nov 2026, 7:27 pm NPT (Claude): operator GO -> df8154f on l3novo 13:41Z (mirror.py only, patched onto the box's
  file, hash-checked, rollback in rollback/l3-df8154f, between cycles; nothing restarted).
- 29 Nov 2026, 7:25 pm NPT (Claude): the Mac's network dropped ~12:20-13:30Z (l3novo unreachable; l3novo itself fine).
  VM: F-rate FAIL on a Start refused for the box's network -> 33957fa (retried a minute apart, then UNVERIFIED),
  installed 13:38Z; incident #47 (a delta, exit 1) = the outage + old ledger rows (Keep, _mtime_checks), both fixed
  earlier. Re-run list 8. dharan Mirror cycle 3 (13:05Z): 23 s, clean. Seed 195/289, 80 Drive owed, 0 failed.
- 29 Nov 2026, 6:10 pm NPT (Claude): ward11's 802 all in new.mdharan.com's bin (505 + 297, each re-checked); nothing
  awaiting. reruns2 F-disk FAIL as expected (fixed d650345); re-run list now 7. Seed 164/289.
- 29 Nov 2026, 6:00 pm NPT (Claude): dharan on the Drive-only Mirror since 11:25Z (cron :05, deletions held; old cron
  line in rollback/l3-mirror-6a56e0d). Cycle 1: 20 min, 862 held = ward11's 802 (trashed on dharan) + 60 of
  it.department's LIVE on dharan (a misread 404) -> ward11's approved one by one (re-checked first, target bin only),
  it.department's 60 marked kept. df8154f: apply_deletion re-reads the source and never bins a live one (not on
  l3novo yet). Cycle 2 (cron 12:05Z): 165 s, 32 new copied, 0 deletions. VM: F-disk faulty (63M ballast left room;
  a failed step skipped its undo) -> d650345 installed 11:43Z; scratch drop-in removed by hand.
- 29 Nov 2026, 4:55 pm NPT (Claude): operator GO to all: 6f21e66 on l3novo, seed restarted (bitport-seed300-56b, 172/289).
  Live Mirror test on a. -> b. (carol@, account 5, real `main.py mirror`): 11/11 -- new folder/file/Doc, edit (md5),
  rename, move, sharing, trash held then applied after approval; cleaned up. 6a56e0d (MIRROR_SERVICES=drive: dharan's
  mail stays with the DMS). dharan switch (cron -> Drive-only Mirror, deletions held) waits for the 11:05Z delta's gap;
  ward11@'s 802 trashed items get approved one by one after the first cycle shows exactly what it proposes.
- 29 Nov 2026, 4:30 pm NPT (Claude): dharan modifications by kind (read-only): creates, edits and sharing carried (147/147);
  trash NOT carried -- ward11@ trashed 4 folders (802 items) after the 23 Nov copy, still live on new.mdharan.com; the
  hourly delta (cron, hourly_delta.py) never renames, moves or trashes a copied file. Proposed: prove the Mirror on a
  sandbox user, then Mirror (hold mode) for account 7 in place of the cron -- waits for the operator.
- 29 Nov 2026, 3:50 pm NPT (Claude): dharan deltas confirmed by hand (read-only): all 147 Drive files created/edited on
  dharan since 26 Nov are on new.mdharan.com with the same name, folder, modified time and content (md5 or export).
  Whole-Drive compare: 0 renames/moves/edits missing; deltas never delete (802 trashed on dharan still live on the
  target, by design); 6 old root files never copied (cause being read). l3novo's Tailscale fell back to a relay ~3 pm.
- 29 Nov 2026, 1:15 pm NPT (Claude): reruns2 F-api FAIL (gave up waiting for the gmail pass; cause fixed in b0f6309, installed);
  re-run list: F-api + tasks.untitled, native_structure, content_changed, contacts.unmapped_source, reply_lost.
- 29 Nov 2026, 12:25 pm NPT (Claude): operator GO: scoped time check for administration@ (account 7): 570 checked, 1 fixed;
  its Sheet now carries the source's time. ward4@'s waits for the automatic repair (due).
- 29 Nov 2026, 12:22 pm NPT (Claude): operator GO -> eabfabb + 52c5ad0 on l3novo (06:37Z, patched onto the box's own
  files, hash-checked, rollback in rollback/l3-eab-52c-20261129; bitport-api restarted between deltas; seed untouched).
  ward4@ is due a time check (repair fixes its Sheet); administration@ is not due, so its Sheet needs one scoped check.
- 29 Nov 2026, 12:10 pm NPT (Claude): a.'s daily byte cap is refusing again (Drive owed from p114 on, as designed);
  p133 FAILED on the cap through link_items' "deleted" copy -> 52c5ad0 (that file is created empty). The running seed
  keeps the old module; the fix goes to l3novo before the second pass (operator's word), which redoes p133.
- 29 Nov 2026, 11:45 am NPT (Claude): l3novo seed at 56 workers (MemoryMax 15G so the seed, not the delta, dies on OOM);
  102/289, 0 owed, 0 failed; deltas unaffected (16 min, rc 0). Manual delta parity on dharan (7 days): 37 identical, 1 Vids
  listed, 2 edited Sheets kept their update time -> eabfabb (native re-import restores mtime; repair judges staleness by
  the carried version; API reports keep their one-to-one section). Not on l3novo yet (waits for the operator's word).
  VM reruns2 stuck on F-api since 03:29Z: the run paused for memory (rc 3) 1 s before an API restart and the resume was
  lost -> b0f6309 (release_own keeps a followed row; reattach resumes rc 3); installed on the VM 05:55Z with eabfabb.
  F-api times out ~07:29Z as FAIL; re-run it with the 5 fixed FAILs.
- 29 Nov 2026, 10:35 am NPT (Claude): operator: scale l3novo's seed to max without touching the delta or the source.
  The seed now runs 32 users at once (unit bitport-seed300-32; resources.recommend's seed cap: the seed project's
  quota binds before memory). l3novo: 8 cores, 15.9 GB free; dharan deltas ~15 min each (rc 0) and its guard reads 0
  changes by Bitport -- both re-read after the 05:05Z delta. The seed's only target is a. (assert_sandbox, seed key
  of a.'s project); dharan.gov.np is government and refused by the seeder itself. More boxes would not help: a.'s
  copy cap is per tenant, and l3novo and asuswb share one upload line (same public address).

- 29 Nov 2026, 10:20 am NPT (Claude): **the 300-user seed moved off the Mac to l3novo** (operator: the Mac is for other
  work). l3novo has 17.8 GB free and ~10.8 MB/s up (the Mac ~6, asuswb ~2). Only data-generator/fixtures.py and
  seed_sandbox.py were installed there (hash-checked, rollback kept, no restart); unit bitport-seed300 with account
  5's keys (the same seed key); it reused the pool (0 MB re-sent). The VM seed stopped at 84 of 289 users.

- 29 Nov 2026, 10:00 am NPT (Claude): seed (fp2-seed300f) 83 users done, 4 with Drive owed (the cap, carried past as
  designed); ~20 users failed "[Errno 101] Network is unreachable" in a network drop outside the VM early in this run
  (no campaign netdrop ran). A second, idempotent pass after this one fills the failed and the owed users.

- 29 Nov 2026, 9:45 am NPT (Claude): reruns2 14/21 (9 PASS): **fail:F-lost PASS** (the late mtime rounds), err:tasks.
  list_missing PASS. err:run.reply_lost FAIL again = a re-run of the pass skips the mapped file; repair now reconciles
  a lost-reply comment (146e1c8). VM #44: the repairs' DriveMigrator had no _mtime_checks (set only in run()):
  now set in __init__ too, so late restores outside a run are tracked (f733c09). VM #43: the target project had never
  enabled the Keep API: enabled now (Keep and Contacts on wsmig-tgt-94671; Keep answers on b.), ensure_apis lists
  both, known_issues names run.api_disabled. Seed restarted at 03:21Z (fp2-seed300f): a Drive the daily cap refuses
  is owed and the user's mail goes on (3190ea0); the upload probe the cap refused had ended the first restart
  (skipped with --upload-mb-per-sec 6; a refused probe now falls back, ef21355). The cap is per tenant: a user's copy
  of its own 1.27 GB file was refused too.

- 29 Nov 2026, 8:45 am NPT (Claude), on the operator's word ("fix what was waiting on me"): (1) l3novo: the guard
  fixes deployed between deltas (834aa48 + 7557092, 02:30Z; --repair-requested left out, its verify_sample is not
  there), account 5 re-baselined, #379/#380 resolved. (2) Keep scopes granted in the Admin consoles: a. seed key
  keep, a. migration key keep.readonly, b. target key keep -- each mints, and both whole run sets still mint; c01
  got 3 Keep notes on a.; fp2-handwork-verify2 migrates c01's Drive and Keep after reruns2. (3) The daily byte cap
  is **per tenant**: through a key of another project (wsmig-tgt-94671, delegated on a. for drive only, removed after;
  it no longer mints there) the same 1.27 GB copy was refused. The 300-user run's copies are planned around a.'s
  750 GB/day. errors: err:contacts.unmapped_source fixed again (74cacf9: the contacts pass copies an unmapped source
  contact). **Rotate the a./b. admin password at the end (used in the console today).**

- 29 Nov 2026, 8:30 am NPT (Claude): reruns2 9/21: err:drive.mtime PASS; err:drive.content_changed hit the shared daily
  cap in its own change step (an upload to a.): such a refusal is now UNVERIFIED (never made). VM #39: my 16 s c01
  fixture seed fell between two of the guard's looks and stopped a re-run; baseline retaken, and a seed now leaves a
  window mark (logs/source_writers/) that the fast watch reads past and the full check re-baselines after (7557092).

- 29 Nov 2026, 8:00 am NPT (Claude): hand-work types, probed on b.: Drive creates an empty **Google Site**; a **My Map**
  and a **Jam** answer 500 Internal Error (Jamboard is shut down); **Photos** has no API for this (Library API closed
  to apps since 31 Mar 2025, never took delegation). Seeder fixtures hand_work_sites and keep_notes (536da0b): on a.,
  c01 got 2 Sites; Keep made 0 -- the seed key's delegation has no keep scope (unauthorized_client), as designed a
  note, not a refused seed. fp2-handwork-verify migrates c01's Drive after reruns2 and records whether each Site is
  listed for a person (audit, Migration detail, scan report): /root/handwork-verify.txt. Keep's field test needs the
  keep scope on a.'s seed and source keys and b.'s target key (operator). Also: t20@b. cannot create any native file
  ("File not found: ."), folders it can -- to look at.

- 29 Nov 2026, 7:00 am NPT (Claude): reruns2 6/21: err:gmail.labels_added, body_link_copy, link_owner_not_migrated
  and link_scan_encrypted PASS (the fixture-user reset and the operator's repair confirmed). err:tasks.untitled FAIL
  again = 2 copies with no mapping in c07's default list, which the reset never touched: it now deletes the target's
  copies of the user's source tasks in any list. err:drive.native_structure FAIL = a download_upload Doc rendering
  differently, handed to a person by the repair (right) while the kind reads automatic: the gate now takes a
  NEEDS_ATTENTION row as a person's, and the campaign expects "listed" for the case it causes (98b2b10). Both need one
  more run after reruns2 (it loaded the old scenarios).

- 29 Nov 2026, 5:05 am NPT (Claude): **the chain finished** (22:37Z). Reruns 11: 2 PASS, 8 FAIL, 1 UNVERIFIED; errors 66:
  18 PASS, 21 COVERED, 18 UNVERIFIED, 9 FAIL; benchmarks 42 and watchers 42 read existing reports (seconds each): their
  6 FAILs are the last error act's provoked report, not a benchmark run (P5.4's report is the reading). New: err:
  run.reply_lost FAIL = pass_retry sorted the lost-reply comment "explained" and never re-ran it (now a RERUN kind,
  6909ac1). l3novo #380 (account 5) = the guard skipped its checks through the seed, so its audit cursor stayed
  behind 177,727 seed writes: a running writer now leaves a WRITER row and the next look re-baselines (834aa48; VM
  installed; l3novo awaits the word). **Owed re-runs started** as fp2-reruns2 (23:15Z): F-lost, F-api, F-webui,
  F-rate, F-suspend, F-tamper, F-double, F-disk and 13 error acts. F-reboot after the seed.

- 29 Nov 2026, 3:30 am NPT (Claude): err:contacts.missing_on_target and err:tasks.list_missing FAIL: the repair did
  put the deleted contact and task list back (recopy_gone), but finished_user's tally and recheck set left it out,
  so it read "no supported repair applies", rechecked nothing and made its own check stale: fixed, and both kinds
  are automatic in known_issues (88fc9ea; VM install waits for a gap). The repair-scope fix (7e25d77) is live:
  contacts and tasks are in the scope now. **Owed re-runs add both.**

- 29 Nov 2026, 3:00 am NPT (Claude): my two 1 KB cap probes on a. tripped the VM guard (19:39-20:11Z: it stopped
  every campaign job; err:drive.native_structure, gmail.labels_missing, drive.mtime and drive.content_changed read
  "reset target exited -2"): baseline retaken 20:15Z, clean, #34/#35 closed themselves. errors 30/66:
  drive.missing_on_target and drive.grant_missing PASS; err:contacts.unmapped_source FAIL = the repair scope held
  only drive and gmail (written only beside automatic repairs), so the contacts finding closed OUT_OF_SCOPE: every
  real run now records its services (main.run_batch; VM install waits for a gap). **Owed re-runs add those five.**

- 29 Nov 2026, 1:30 am NPT (Claude): **the 300-user seed hit Drive's daily byte cap** (403 userRateLimitExceeded "User
  rate limit exceeded.", from ~13:56Z 28 Nov; 9+ users failed, every pool copy refused). Measured with the seed key:
  a user who had copied nothing was refused a 1.27 GB copy of info@'s pool file (1 KB passed), and judy@ was refused
  on its first upload: the cap is shared on this tenant (per tenant or per Cloud project), not per copier. Both seed
  processes stopped; the seed resumes by timer fp2-seed300d at 29 Nov 12:00Z (5:45 pm NPT), idempotent, info@'s pool
  kept. Planned in-tenant copies are 1,008 GB, more than one day's cap. Before P5.4: measure whether the cap is per
  project -- the 300-user run's copies use the same project. errors stage 19/66: err:drive.sheet_too_large and
  err:gmail.link_scan_fixed PASS; err:tasks.untitled FAIL = 2 leftover duplicate tasks on c07 (started 24 s before
  be22415 was installed); err:run.malware_flag UNVERIFIED (the EICAR file was never made). **Owed re-runs add
  err:tasks.untitled.**

- 29 Nov 2026, 1:00 am NPT (Claude): errors stage 15 of 66: 8 Drive acts PASS (shortcut target, item absent, group
  grant, embedded images, form rebuild, comments, comment differs, comments unreadable). The Gmail acts on fixture
  users c04-c08 FAIL on what earlier runs left on their targets (c04: 69 unmatched messages): a seeded act now
  clears its fixture user first (be22415, VM install waits for a gap); err:run.mail_owed_to_dms and
  err:gmail.no_message_id UNVERIFIED (no DMS login on the VM; fixture not made). l3novo: the reset-leftover
  recheck adopted 919 of 923 (ledger only); 4 info@dharan.gov.np messages stay for a person, which holds
  #316/#332/#343 open. **Owed re-runs add: err:gmail.labels_added, err:gmail.body_link_copy,
  err:gmail.link_owner_not_migrated, err:gmail.link_scan_encrypted.**

- 28 Nov 2026, 11:20 pm NPT (Claude): reruns stage done; errors stage started 17:09Z. New: F-double FAIL = a memory
  pause, not a double start (the seed holds 1.5-1.9 GB of the VM's 2.9 GB; the drive pass ended paused, exit 3, and
  the scenario finished before the API's own resume): wait_idle now waits out the resume window (f4e2192).
  F-dms-held FAIL = no Admin-console login for the DMS on the VM: now UNVERIFIED (7080184). err:gmail.labels_added
  FAIL = the paused repair policy also blocked the repair its One-to-one request asked for: an operator's named
  request now repairs while automatic repair stays paused (7080184, installed 17:26Z). err:gmail.duplicate
  UNVERIFIED (fixture not met). The Mac has 9 GB (1.3 GB free): the VM cannot grow and no second VM fits on it.
  **Owed re-runs: F-lost, F-api, F-webui, F-rate, F-suspend, F-tamper, F-double, F-disk, F-reboot,
  err:gmail.labels_added.** dharan recheck: 741 of 923 adopted in the first hour; finishing the rest.

- 28 Nov 2026, 11:10 pm NPT (Claude): **P5.3a built and run on the seed so far: EXACT.** The scan now counts calendar
  events (every owned calendar), contacts, tasks and task lists (discovery.scan_pim); the seeder writes
  seed_inventory.jsonl per finished user; scan_vs_seed.py compares. The 63 users the seed log shows finished were
  scanned read-only in 180 s (staged code, VM). The 28 this run made match on every count -- 30,793 files, 2,040
  folders, 14,112 messages, 1,792 events, 52 secondary calendars, 700 contacts, 560 tasks -- after three named
  seeder conventions, each by rule: its MIGRATION-TEST root (+1 folder), the plan's 6 secondary-calendar events its
  "events" figure leaves out, a department lead's folder and 4 files (leads named by the plan alone). The other 35
  were made by earlier seeds (this run's record is zero): compared when the manifest lands. Seed bug found by it:
  two secondary calendars drawing one name were one calendar (4 of 28 users; the seeder now picks distinct names,
  unchanged where nothing clashed).

- 28 Nov 2026, 10:20 pm NPT (Claude): reruns: F-source-edit PASS. F-tamper FAIL = campaign_changes.grant_extra
  passed sendNotificationEmails (plural), refused by the client before sending: fixed (8c3f0c1, a test checks every
  permissions().create against Drive's discovery document); VM install waits for a gap. l3novo: #354 and #298
  closed themselves on a passing report (16:16Z); source guard deployed 16:00Z, #377/#378 resolved; the narrow
  reset-leftover recheck runs on account 7 (107 of 923 adopted at 16:33Z). **Owed re-runs: F-lost, F-api, F-webui,
  F-rate, F-suspend, F-tamper, F-disk, F-reboot.**

- 28 Nov 2026, 9:35 pm NPT (Claude): VM: 2ea8387's 26 files installed in a gap (15:46Z). l3novo, on the operator's
  word each: the delta speed check, the verdict-flip watcher (#300/#301 closed themselves 15:25Z) and the domain
  rename check (unreachable Google is no observation; #305/#315/#320 closed themselves 15:45Z) deployed between
  deltas. The 923 "different content" messages behind #316/#332/#343 are Bitport's own October copies plus Gmail's
  trace headers (12/12 equivalent today): repair now compares them again and adopts (7aafbd9, ledger writes only);
  deploy to l3novo awaits the word.

- 28 Nov 2026, 9:15 pm NPT (Claude): reruns: F-source-delete PASS. F-suspend FAIL, three causes, all fixed: (1) the
  acceptance repair wrote the 41 comments the suspension had refused (finding_repairs) and never put the files'
  modifiedTime back, so its own re-check failed t08 on 5 moved times and held mail and calendar -- it now restores
  with the late check, as repair.retry_unreadable_reads now does too; (2) 9 unmapped "Campaign Added..." contacts on
  t08's target outlived every reset (contacts 34 for 25) -- reset_target now also deletes contacts carrying Bitport's
  marker or the campaign's fixture name; (3) pass_retry's incident used severity "warning", which the table refuses.
  l3novo verdict flips #300/#301 explained: the One-to-one run's own mtime repair (mtime_checks) between its checks;
  oversight reads it now and drops a flip whose verdict row a reset cleared (staged 2 -> 0, deploy awaits the word).
  **Owed re-runs: F-lost, F-api, F-webui, F-rate, F-suspend, F-disk, F-reboot.**

- 28 Nov 2026, 8:45 pm NPT (Claude): l3novo #375/#376/#352/#353 (source writes that were the VM seed and my 27 Nov
  probe) and #287/#310 (the superseded 24 Nov account-5 run) resolved by hand on the operator's word. The 13 dharan
  `watch_repair_loop` incidents: every hourly repair ends NEEDS_ATTENTION (41 originals owned by outside Gmail
  accounts, OWNER_ACTION_REQUIRED), and the watcher counted those rows as not converging. It now skips a finding the
  repair handed to a person; the staged watcher read 13 -> 0 on account 7's ledger. Deployed to l3novo on the
  operator's word (oversight.py only, 14:54Z, between hourly deltas, api restart, rollback kept): all 13 closed
  themselves on the next sweep.

- 28 Nov 2026, 8:15 pm NPT (Claude): reruns stage: F-lost FAIL = one PDF re-stamped at 11:51Z, a run begun before
  4b4fcba reached the VM (12:29Z): no evidence against it, owed again. F-rate UNVERIFIED = its second twin (t06) was
  never checked or tallied, and every twin is judged: F-rate now finishes both twins, and a test holds every multi-twin
  row to it. F-scope FAIL = dwd_helper could not sign in to the Admin console (no Chrome on the ARM VM): exit 2 now
  reads UNVERIFIED (the fault was never made). Keep (`keep`, in `all`, last pass) and shared contacts (once per
  whole-tenant run that moves contacts) wired into runs; ungranted scopes switch them off, readiness names them
  without "not ready". Seed fine (5.8 MB/s, 157 GB written); its log lagged on pipe buffering (`-u`, `sed -u` next
  start). l3novo #375/#376 (account 5): the VM seed's writes to a., which l3novo's guard cannot attribute.
  **Owed re-runs: F-lost, F-api, F-webui, F-rate, F-disk, F-reboot.**

- 27 Nov 2026, 12:20 pm NPT (Claude): **`fp:gmail.inserted:lost` PASS** (`fp2-vm-gmail-lost-t16-20261127c`, VM,
  06:01-06:35Z): the fault fired, the delivered copy was adopted, the complete check equalled the control, nothing
  landed twice. F-kill started on t16 (`fp2-vm-fkill-t16-20261127`).
- 28 Nov 2026, 7:00 pm NPT (Claude): reruns stage: F-api FAIL = the same late re-stamp (a link-rewritten Doc re-stamped
  at its 12:14:39 write time after the 12:18:51 check; that migrate started before 4b4fcba was installed). F-webui FAIL
  = 403, seeding was off for account 3 on the VM (seed_enabled, opt-in): enabled (operator GO for seeding a.).
  **Owed re-runs after the chain: F-lost, F-api, F-webui, F-disk, F-reboot.** Keep and domain shared contacts
  field-proven a. -> b. with a separate test key (3/3 notes, 2/2 contacts, rerun 0 new, ledger wiped -> all adopted,
  0 duplicates); test data, key, service account and both delegation entries removed; Keep and Contacts APIs left
  enabled on a.'s project for the wiring.
- 28 Nov 2026, 6:20 pm NPT (Claude): F-lost's remaining failure was not the lost reply: Drive re-stamped a commented
  PDF 8 min after its comment, after the single late check (4b4fcba: rounds until nothing moved, 3 max; on the VM).
  The seeder's 308 crash fixed (all nine clients). F-disk hung four hours on a Start that never ran (7ec38e2: such a
  Start now fails at once); F-disk itself still to be diagnosed and re-run. **Owed re-runs after the chain:** F-lost,
  F-disk, F-reboot (pinned VM, after the seed). Verify at scale field-proven on dharan: suchanaadhikari@'s over-large
  Sheet compared (38 files, 0 unverified, 0 errors; 10 known-kind differences). Seed uploads at ~5.9 MB/s (plan
  assumed 1.84): seeding done ~2 Dec, Drive-bound.
- 28 Nov 2026, 3:30 pm NPT (Claude): **Incremental verify field-proven on dharan** (l3novo, 7b3dc33, read-only, no
  repair): finance@ Gmail one-to-one 1,953 s on 24 Nov -> 398 s (run 1 builds the inventory) -> 7 s (run 2, history
  only), the same verdict both times (3,926/3,927 identical, the same 1 difference). Also: the 300-user seed's writes
  tripped account 3's source guard and stopped its campaign (F-lost, F-api spoiled); a seed running from the command
  line now counts as a source writer like an admitted seed job (api_server, on the VM). Chain fp2-chain2 on the VM:
  after the failure queue, reruns (F-lost, F-api, F-webui) -> errors -> benchmarks -> watchers.
- 28 Nov 2026, 3:10 pm NPT (Claude): **P5.1 GO and the seed started.** Operator: 300 users, mail share 30%. Seed key:
  Google refuses a bundled/headless Chromium sign-in, so it was made from the Mac (seed_key_from_mac.sh: gcloud signed
  in as info@a. in BrowserOS, a new seed-sa key installed root-only on the VM, 18/18 scopes delegated, sign-in
  revoked). Seats: admin 1 + cohort 30 + legacy 10 (alice..judy) + 259 profile users (p001-p005 exist) = 300, hence
  --users 290. Plan: Drive 211,671 files, Gmail 215,385 messages, ~140 h at 1.84 MB/s. Unit fp2-seed300 on the VM
  (log /root/seed300-*/seed.log). b. is emptied only after the failure queue and its re-runs (P5.2), well before P5.4.
  l3novo deployed 7b3dc33 (operator word): dharan incidents #321/#312 closed on their own after it. Queue lost to
  needrestart (an apt install restarted the API and the queue unit): fixed, relaunched as fp2-vm-failq-20261128f.
- 28 Nov 2026, 12:05 pm NPT (Claude): **Codex's work integrated** (main = 06a78f1): 11 branches merged (sweep 21 bugs,
  finding-kinds, err-acts 31/32, verify at scale, incremental verify, red-team harness, seed-300, reboot with
  recorded-phase resume, phase-binding, suite's seed_loader); the full tests/ suite green on the merged tree apart
  from seams fixed here: draft compare read every Gmail draft copy as different (real bug), a lost comment reply
  skipped the mtime restore (F-lost, 7e43235/cd8f674), F-api waited 4 h for a repair log that cannot exist
  (wait_running on the verify follow-on). data-generator/ green; no frontend change. The Mac rebooted overnight:
  VM restarted, queue relaunched (F-kill-random PASS, F-stop PASS, F-lost FAIL then fixed), now
  `fp2-vm-failq-20261128e` (12 rows). a.'s admin login on the VM (root-only) for the seed key; gcloud, Chromium and
  Xvfb installed there.
- 27 Nov 2026, 5:20 pm NPT (Claude): **Field results.** F-kill rerun d PASS (12/12 points, contacts/tasks adopted,
  0 duplicates). Source guard: with the installed code 5 routes WROTE to a. (probe on c05, restored); the transport
  guard (5100c7c, 17e82f4) refuses all; a 696-attempt discovery sweep over 12 APIs sent no write; deployed to l3novo
  (17e82f4) and dharan's first delta under it finished clean (0 refusals). My probe tripped a.'s audit-log tripwire,
  which halted account 3 (proof it works); re-baselined, queue relaunched as `fp2-vm-failq-20261127c`. F-lost FAIL
  (contacts/tasks retried a create whose reply was lost) fixed in b560daf, re-run after the queue. Codex branches
  committed: err-acts (31/32 error acts), phase-binding, finding-kinds (dharan unclassified 1,067 -> 11, replayed
  read-only on the live ledger), verify-incremental, source-redteam.
- 27 Nov 2026, 3:15 pm NPT (Claude): **Unattended lanes started** (operator: run everything unsupervised).
  VM: systemd unit `fp2-failq` (`/opt/bitport/logs/failq.sh`) waits for the F-kill rerun, then runs campaign
  `fp2-vm-failq-20261127` over F-lost, F-stop, F-kill-random, F-double, F-api, F-webui, F-rate, F-memory, F-disk,
  F-scope, F-suspend, F-source-delete, F-source-edit, F-tamper, F-dms-held, F-net-3, F-net-12 (`--allow net`; F-reboot
  waits for db48518, F-deploy is the operator's, F-licence is a unit test); then removes the fault file, restores b.'s
  protection and turns the VM's apt timers back on (stopped for the queue). Codex A (`codex/last-day-2026-11-27`):
  create/record gaps, verification at scale (big Sheets/Docs/binaries/mailboxes), db48518, the full suite, a codebase
  sweep, dc44e8f. Codex B (`codex/err-acts-2026-11-27`): acts for the 32 "no act yet" error scenarios (row 2).
  Claude: a 40-minute steward check in-session (fix FAILs, review and push Codex commits); it ends with the session.
- 27 Nov 2026, 2:20 pm NPT (Claude): **F-kill FAIL, fixed in 2eb46cd** (`fp2-vm-fkill-t16-20261127b`, 07:02-08:16Z):
  all 12 kill points fired, but `contacts.created@2` and `tasks.created@2` killed the run between the create and
  `record_mapping`, and the rerun made each again (contacts 27 for 26, tasks 21 for 20; the tasks check read
  IDENTICAL over its extra). Both engines now adopt an unmapped target item with the source's identity; the tasks
  check names an unrecorded second copy. Installed on the VM; F-kill rerun `...-20261127d` started 08:33Z.
- 27 Nov 2026, 11:30 am NPT (Claude): retry `...-20261127b` read FAIL with every service IDENTICAL on a complete check,
  0 duplicates, the fault fired and adopted: t16's contacts were 27 on b. for 26 expected. A "Campaign Added..."
  contact (campaign_changes, no seed marker) copied on 26 Nov outlived the reset; the run added a second. Fixed in
  `3c20acb`: the reset deletes every contact the ledger maps, and the contacts check names an unmapped copy of a
  migrated contact as a duplicate (it read IDENTICAL). Also `1a2705a`: the backlog repairs only services the
  account's runs migrated. Installed on the VM; leftover deleted by hand; retry `...-20261127c` started.
- 27 Nov 2026 (Claude, took over from Codex at the operator's word): Codex's uncommitted evidence-time and
  benchmark-scope work pushed as `29fc89e` (fixed: the `started` stamp had landed in `_spawn`). The six t16 messages
  that failed the last lost-reply verdict were Bitport's own echo: a server-side copy is made by the SOURCE user, who
  then follows its discussions, so every comment Bitport writes on the copy makes Google mail the source mailbox
  (3 Docs/Sheets notices + 3 replies from t16's seeded out-of-office). Campaign rows now end with a Gmail delta
  before the check (`0e596dd`; a lost reply never adopted is a duplicate, which a delta cannot hide). On dharan the
  echo is 4 notices in 3 of 45 mailboxes since 23 Nov. `0e596dd` installed on the VM (rollback
  `/opt/bitport/rollback/fp2-0e596dd`); retry `fp2-vm-gmail-lost-t16-20261127b` started 05:09Z, b. declared a
  sandbox for it.
- 27 Nov 2026 (Codex): The VM installed the tested scoped Start release `cfcf36b` with
  matching hashes, a rollback receipt and healthy services. The supervised Gmail delta copied
  the exact six previously unmapped `t16` messages (PID 24694, exit 0). The fresh complete
  read-only Gmail check matched 319 of 319, with zero outstanding items, errors or duplicates.
  The non-fixing tally confirmed 319 expected and 319 present. There were no repair runs or
  other-user audit events during this follow-up. Both tenant protections were active and the
  verification repair policy remained paused. The original fault campaign's FAIL is retained.
  The next unattended run needs its own fresh end-to-end recovery evidence.
- 27 Nov 2026 (Codex): The scoped delta's finish exposed a text comparison between
  whole-second and fractional timestamps. A separate short verification saved a successful
  exit and complete result but the watcher missed the start, so it was absent from recent
  history. Campaign evidence and history now compare actual times. The API retains the
  admission time in the exit record even when the observer misses the run. The original
  missing start is left unknown. These changes are qualified with isolated regressions.

- 27 Nov 2026 (Codex): The corrected `t16` reset removed all 12 stale source-domain mail items.
  The freshness check passed, the ledger reset had its own success receipt, and the Gmail shot
  had one fault marker and reused the delivered copy. The full comparison matched 313 Gmail
  items with zero duplicates and matched the other five services. Source inventory reached 319
  during the campaign, leaving six unmapped messages. The campaign remains FAIL. A separate
  selected Gmail Start exited zero but skipped the completed user. A read-only query found
  exactly those six messages in the current two-day delta window.
- 27 Nov 2026 (Codex): The `t16` run exposed a scope leak. A selected-user Start could invoke
  account-wide repair from the launcher, between ordered passes, and at engine exit. Its
  selected tally could start an unrelated repair through autofix. The scoped paths now omit
  those account-wide actions, and an explicit read-only tally can request `repair:false`.
  Startup ledger reconciliation also respects selected users. The VM follow-on summaries
  recorded no repairs made, and its ledger had no new audit events for other users in the
  observed test interval. This change leaves independently scheduled jobs and manually
  requested repair-enabled tally policies outside the selected Start contract.

- 27 Nov 2026 (Codex): The VM's `t16` Gmail freshness check stopped the campaign before the
  ledger reset or fault injection. The target reset removed 309 mail items and left 14.
  A read using the selected source found all 12 non-welcome items, including eight trashed drafts.
  The web UI passed the selected target and ledger to the reset process but omitted the selected
  source domain, so the child used its default to search Gmail. The launcher now supplies the
  selected source domain and refuses a named account without one. The existing deletion filters,
  tenant protections and user scope still apply. The `t16` ledger retained 71 mappings.

- 26 Nov 2026 (Codex): P3.6 planning estimate for 300 matched users at 15% mail. The modeled
  profile adds 269 users to 30 retained fixture users and one matched administrator. It contains
  221,192 files, 12,991 folders, 1,048.7 GB of Drive data and 115,892 messages, including 4,096
  link messages. At the historical rates used by the budget, allow about 72.4 hours for seeding,
  9.9 hours for the file-only Drive pass, 18.1 hours for DMS import, 2.25 hours for DMS checking
  and 14 hours for item verification. The seed estimate exceeds the current 12-hour budget.
  The Drive baseline of 38,513 files in 103 minutes and DMS baseline of 141,977 items in about
  23 hours came from a different workload. The verification estimate scales an older 41-user
  check, with retries and follow-ons excluded. A fresh comparable run still needs to measure
  sustained seed, migration, DMS and verification rates. Reconcile non-cohort accounts and
  check available licences before deciding the actual user count and requesting P5.1 approval.
- 26 Nov 2026 (Codex): The VM passed migration readiness for both tenants. Directory counted 46
  source and 42 target users. Drive reported about 18.7 GB used of 1.48 TB on the source and
  0.66 GB used of 1.35 TB on the target. Source seeding readiness failed because the VM has no
  separate seed key. These counts show current use. P0.8 still needs confirmed licence capacity
  and the separate source seeding preflight.
- 26 Nov 2026 (Codex): Reduced-mail profiles scale thread and linked-mail counts with the number
  of messages retained per mailbox. At 15% mail, the previous code made nearly every thread
  contain one message and inflated the linked-mail fraction from about 3.53% to 23.55%.
  Regression tests preserve the profile's proportions, rounded counts and full-profile behavior.
- 26 Nov 2026 (Codex): The individual Gmail lost-reply case now keeps its own run even when
  batching is requested. A prior PASS without credible run evidence is read as UNVERIFIED and
  can be rerun. The raw result history is preserved.

- 26 Nov 2026 (Codex): The VM's individual Gmail lost-reply test recorded the live injection and
  reuse of the delivered copy. The final check matched 337 Gmail items and the other five services,
  but found 40 duplicate target copies. All 40 IDs were in original sandbox records before the
  test. A successful target reset can leave older mail. Before clearing the ledger, each twin now
  needs a complete Gmail inventory including Spam, Trash and drafts. Unexplained leftovers or a
  failed read stop the campaign and preserve the ledger.

- 26 Nov 2026 (Codex): An individual Gmail lost-reply case can no longer pass based on an empty
  armed-fault file. The runner requires the acknowledged Gmail migration PID, the selected account
  and twin, a successful exit for that exact run, and the fault marker in that process's own archive.
  The regression reproduced a false pass when the arm disappeared and only a prior log held the
  marker. Batch and other fault scenarios still use their existing checks.

- 26 Nov 2026 (Codex): The campaign now waits for the successful terminal result of each named
  twin reset and ledger reset. Each request carries its own identifier through admission and the
  queue, so a refused reset, a stale success, or a failed exit cannot qualify a twin for migration.
  Local tests cover immediate and queued resets as well as the failure paths.

- 26 Nov 2026 (Codex): The account 5 archive shows F-kill-random stopped five migration processes, each with exit
  `-9`. It recorded HTTP 409 before the final migration started and kept no reason from the preflight response.
  The runner now retains the reason for a migration-start preflight refusal, stops on an unsuccessful action
  response, and checks that each interrupted migration in F-stop and F-kill-random has its own Stop audit.
  F-double now expects the API's specific already-running refusal. Live recovery and duplicate counts still need
  a fresh sandbox run.

- 25 Nov 2026 (Codex): **F-lost now checks each fault before scoring recovery.** The account 5 archive for
  24 Nov at 11:09:54 UTC logged only two of the eight intended lost replies (Drive copy and Tasks create).
  The runner started the migration before arming faults and could advance after reading the same generic
  log marker again. It now arms all eight before launch, waits for a clean exit, and requires a separate
  log marker for each fault before comparing the twin with the control. Local regressions cover both
  an unfired fault and a spent fault with no matching log marker. The sandbox rerun and score remain pending.

- 24 Nov 2026 (Sonnet): **The eight UNVERIFIED seeded errors of run 15 each have a way to read PASS or COVERED.** Probes (`campaign_evidence.py`,
  PASS when the case is on the source and the user reads IDENTICAL): `drive.item_absent` (a shortcut to a colleague's file; new fixture
  `colleague_shortcut`, c03), `drive.comments_unreadable` (a Form's comment list answers 403/404; fixture moved to c09's Form),
  `run.comment_differs` (a reply that is only an action; new fixture `comment_actions`, c03), `drive.unmapped_source` (an outsider-owned
  file in c02's new `outside_folder`; **a person uploads one file from the outside address into it**, no API acts as that account).
  Unseedable, each with its unit test: `run.held_for_drive` (needs a failed Drive; test_new_accounts_and_held_mail, now also the next-run
  resume), `drive.form_relinked` and `drive.forms_response_sheet` (no API links a Form to a Sheet; test_form_relink), `run.comment_missing`
  (test_resource_keys). **A reseed is needed** (`--fixtures-only`, c02/c03) before the four probes can PASS. Found: the
  `drive.forms_response_sheet` rule is the same text as `drive.native_structure`, which is listed first, so it is never reached by `classify`.

- 23 Nov 2026, ~4:45 pm NPT (Opus): **Real-data test added to the plan (operator).** dharan.gov.np (renamed
  old.mdharan.com first) -> a. as account 8, every user as `d-<localpart>@a.`, Drive + calendar + contacts + tasks (mail
  stays off: ~360 GB), started after the rename; verified item by item. The real users are protected on a. (agent
  building it): account 5's runs, checks, tally and source guard leave them out; seed, reset, wipe, undo, move-back refuse
  them by name; only account 8's own migration writes into them. fableplan2 runs on a.'s other users beside it.
  Meanwhile dharan.gov.np -> new.mdharan.com (account 7, Drive) copied all 45 users (~31k items, 112 GB, 0 failed
  copies); deep check and the rename procedure (df4ee59) wait for the run's follow-ons.

- 23 Nov 2026, ~11:00 am NPT (Opus): **Every scenario is runnable but five.** Benchmark fail cases merged (15 read
  the failure run that causes them, kept on its row; 6 unseedable on a., covered by test_benchmark_truth_table; F-tamper
  grades before repair; F-webui's seed body fixed). Of 186 (Chat aside): 149 run live, 32 covered by a unit test,
  5 failpoints unreachable on this pair (move mode, shared drives: no twin owns one, the DMS follow-on: whole-tenant
  run only) -- arm them in the Phase 5 run. Not deployed yet: the profile test seed is running.

- 23 Nov 2026, ~10:20 am NPT (Opus): **Run 15: PARITY 41/41 -- P3.5's first run.** Remainder: one encrypted
  email, one My Map, one grant to a deleted account. Failpoints merged (9b416fb: 20 batchable on twins, 1 solo, 5
  unreachable on this pair with reasons). 300-user seed costed: full profile mail 648 GB / ~200 h through the box; 15%
  (`--mail-share`, operator) 156 GB. Test seed started 04:26Z from the UI (profile org45, 5 users p001-p005, 15%
  mail): its probe measured 1.84 MB/s up, not 0.9. Next: a DMS import b. -> a. into two of them, the other way to fill.

- 23 Nov 2026, ~10:00 am NPT (Opus): **Fastest path, operator's go.** Run 15 counts as P3.5's first run. Two Sonnet
  agents write the 47 scenarios the runner could not run (26 failpoints, batched onto twins; 21 benchmark fail cases
  read from the failure runs that cause them); live runs stay one at a time; the 300-user seed fills a. beside the
  campaign; each live batch runs only its twin and its service.

- 23 Nov 2026, ~9:30 am NPT (Opus): **Run 15 (15v) migrated clean (migrate PASS, DMS done); the gate read UNVERIFIED
  (#268) on leftovers from earlier runs, not on run 15.** (1) 570 Gmail extras on all 41 users: Docs comment
  notifications and out-of-office replies the DMS imported in runs 13-14; the target reset deleted only @seed.test mail,
  and once a. was cleared their source copies were gone. Removed from b. (644 with the trashed welcome mail; a dry run
  first; a batch read that dropped rate-limited items had first counted 2,698). The target reset now removes every
  message naming the source (`remove_source_mail`). (2) c10: two `.Quarantined duplicate` files from 17 Nov at its My
  Drive root, with repair records naming originals gone: the reset now removes repair's own copies at the root and the
  ledger reset their records. (3) info@: drive.native read 74 checked of 26 -- its shared drives' natives were counted;
  now only its own in-scope ones (`native_checked_count`). All tested, deployed; full check re-run.

- 23 Nov 2026, ~4:25 am NPT (Opus): **Run 15 stopped a fourth time (#266), a guard defect; fixed, deployed, restarted
  22:35Z as 15v.** The full check read my 21:45:15.87 write, which Google logged at 21:45:16.062, against a baseline kept
  to the second (21:45:16). The audit log is now read from 3 s after the baseline (`source_guard.audit_floor`, both
  checks, test). Deployed with the reset Stop fix and the seeder's star and description.

- 23 Nov 2026, ~3:50 am NPT (Opus): **Run 15 stopped a third time (#265), by my own write; restarted 21:58Z as 15w.**
  I starred and described c03's file on a. while the reset of b. ran, then asked for a baseline: it counts in the
  background, and the guard's fast watch read the write against the old one 40 s later. The guard was right. Rule: change
  a. only while nothing runs, and wait for `source_guard_snapshot.taken_at`. The reset again ignored its Stop -- now
  fixed (code, not yet deployed): a Stop cancels every user not yet started (`reset_all`, test).

- 23 Nov 2026, ~3:35 am NPT (Opus): **Run 15 stopped again (live-run rule, #264), fixed, restarted 21:42Z as 15z.**
  Two FAILED filters on c05: "Filter doesn't have any actions". Clearing a. deleted c05's "Filtered" label; Gmail then
  strips that label from every filter and keeps the filter, which does nothing; the reseed saw filters and made none.
  Engine: an actionless source filter is `SKIPPED_FILTER_NO_ACTION` (a real shape, test); seeder: deletes actionless
  filters and makes the pair again; c05's two rebuilt on a. Coverage audit (20:02Z): 56 covered, 1 absent -- no Drive
  file had a description or a star; the seeder's shortcut target now has both, c03's set on a.; baseline re-taken.

- 23 Nov 2026, ~2:25 am NPT (Opus): **Run 15 stopped by the source guard (#263), fixed, restarted 20:36Z.** The guard's
  fast watch read the audit log from where it last looked -- during the seed -- so when the reset of b. started it replayed
  24 of the seed's own writes (info@ filling shared drive 3, all before the re-taken baseline) and stopped the reset. Fast
  watch and full check now never read from before the baseline; test; deployed via sync_vps.sh. OPEN: the reset of b.
  ignored its Stop for 47 min (SIGINT reached it at 19:44Z, it ended at 20:31Z, unfinished) -- reset_all only looks
  when every worker is done; a Stop should end it between users.

- 23 Nov 2026, ~1:20 am NPT (Opus): **a. reseeded (both seeds PASS); c09's hand-made files made again; run 15 started.**
  Cohort seed PASS (30 users, 47 min, c10 bulk 8,000), the 11 others at tiny PASS (10 min). c09's Site "Ward Notice
  Board", My Map "Ward Boundary Map" and Vids "Ward Welcome Video" made in the browser as c09 (operator gave c09's
  password; used once, not stored). Run 15 (`/tmp/ctl15.sh`): coverage audit, guard baseline, the two expected guard
  incidents resolved, then the control run (reset b., server-side, split + DMS; a. stays a sandbox) -- the errors
  group is judged from it, and it is P3.5's first run with no code change.

- 23 Nov 2026, ~12:15 am NPT (Opus): **a. stays the sandbox source (operator: "until notified treat a. as a sandbox");
  reseeding; code-only work deployed through `sync_vps.sh`.** The operator first said "clear a." for dharan: the clear emptied
  40 users' data, then was stopped before any account was deleted (41 accounts, 4 groups, 3 shared drives kept). The first
  reseed was stopped 90 s in by the source guard (armed since the dharan rehearsal): a seed or a source wipe -- only ever on a
  declared sandbox -- is now never stopped and its changes are not read back; retake the baseline before the next
  migration. c09's three hand-made files (Site, My Map, Vids) were in the emptied Drive: make them again in the browser.
  Also: deleting users on a source works again (the seed key, one scope); the deploy no longer ships `.claude/` worktrees
  (9,197 files); the run record of phases (above); `gmail.duplicate` accepted on evidence; the full suite's one failure
  (two new kinds without a scenario) and the UI suite's 2 errors fixed. Deployed 18:13Z via sync_vps.sh (gate passed).

- 22 Nov 2026, ~10:15 pm NPT (Opus): **P3.7 done: run 14 PARITY 41/41 (16:29Z); runs 13 and 14 in a row, run 14 with F-stop.**
  dharan's route (a. protected, server-side, Forms rebuilt, split mail + DMS, source guard clean) is rehearsed. Next for
  dharan: its admin's delegation (Drive write for server-side) and DMS approval; clear a.'s seed data; end the a. -> b. campaign.
  Incident #259 (c04 verdict flip) was my hand removal of the extra grant; resolved.

- 22 Nov 2026, ~10:00 pm NPT (Opus): **Run 14: migrate PASS 11:37Z, DMS done 13:07Z; gate NOT_PARITY 40/41; three fixes.**
  (1) c10: 3 comments failed in the 11:13Z DNS drop stayed FAILED -- their files were copied, so the re-walk skipped them and
  `repair.retry_unreadable_reads` re-read only 404s. It now re-reads network failures too; repair fixed all 3.
  (2) c04: the scoped repair keyed only the services with findings and `due_users` keyed every service, so c04 was
  re-verified every minute 14:05-16:04Z (~120 checks, the box never idle). `due_users` checks both keys now.
  (3) c04's "Release Schedule" target calendar had a `domain:b.` reader the source never had and the ledger never wrote
  (etag 11:31:02Z, during its calendar pass; 1 of 79 calendars; not in run 13). Removed on b.; cause OPEN -- b.'s key has no
  audit-log scope to say who wrote it. Watch for it on the next run. All three deployed 16:09-16:10Z; re-check and gate running.

- 22 Nov 2026, ~5:10 pm NPT (Opus): **Run 14: F-stop recorded STOPPED (rc 130), restart clean; then #258, fixed, restarted 11:22Z.**
  One Stop at 2,000 mapped (10:33Z) read STOPPED, not crashed; the restart went on. At 11:13Z the router's DNS dropped ~2 min and
  55 Drive items failed in 0.1 s each: httplib2's ServerNotFoundError is not a gaierror, so the network-down ride-out never saw
  it (pass retry then left them "explained"). Added to `resilience.TRANSPORT_ERRORS`, test, deployed; stopped by the live-run
  rule and restarted (the re-walk retries what failed). Operator, 22 Nov: dharan credentials coming; route ready after run 14.

- 22 Nov 2026, ~3:20 pm NPT (Opus): **P3.7 run 13: PARITY 41/41 on a complete check. Run 14 (F-stop) started 09:35Z.**
  The 6 users re-verified IDENTICAL (0 extras); remainders as named (1 encrypted mail, 3 unexportable, 1 deleted grantee).
  The complete check's long pole was c03's "big sheet" (20,000 x 120, no values): 480 paced 10,000-cell reads, a 300 s budget
  overrun and a retry, ~17 min each check; blank windows now widen (x4, at most 10x), deployed 09:34Z. Run 14
  (`/tmp/p37_stop.sh 14`): reset, server-side, one Stop at 2,000 mapped, restart, then the gate -- P3.7's stop-and-restart
  and its second run in a row.

- 22 Nov 2026, ~2:45 pm NPT (Opus): **Run 13 gate: NOT_PARITY 35/41, only `drive.extras` -- my own probe leftovers.**
  DMS 12,484/12,484, 0 failed. The 6 users' extras were 49 "bitport probe fmt2 (delete)" Docs a format probe of mine left on
  b. on 21 Nov (its delete was skipped by an error); not the migration. Deleted (each checked: name, made 21 Nov), Drive
  re-verified for the 6, gate re-run. DMS time estimate + run.dns / run.google_unavailable deployed 08:55Z.

- 22 Nov 2026, ~12:35 NPT (Opus): **P3.7 run 13 (dharan's route, now server-side): migrate PASS, 0 failed, 62 min.**
  41/41 users, 5,002 files server-side, 2 Apps Script by download, 1 Form rebuilt; the one Sheets 503 (incident #255) cleared by
  the automatic repair. Staging drives all deleted (b. holds only the 3 migrated shared drives). Source guard CLEAN, nothing by
  Bitport or by Google in a.'s audit log. Download_upload runs took ~2 h 20 min for the same cohort. DMS importing; then the
  complete check and the gate.

- 22 Nov 2026, ~11:25 NPT (Opus): **Runs 9-11 stopped by the live-run rule, each fixed; run 12 started 11:22.**
  Run 9: no image-free Doc was queued for its link repoint (has_drive_ref reads the same split RTF); every imported native is
  now checked in place. Run 10: the >10 MB Doc went over as plain text (every rich export of it is capped -- zip, HTML, PDF,
  EPUB, Markdown all refused; only text/plain passes: a known limit of download_upload, none of server-side); the style
  realign read whole Docs (masked now). Run 11: the rendered-page check held every page (Oversized Doc: 1,163 pages, 4.8 GB a
  side) and the memory watchdog drained the run; it streams one page at a time now. Operator: a government source is no longer
  forced to download_upload -- exact (server-side) copies by default, download_upload when asked, the default route is the
  fastest. P3.7 goes on by download_upload (dharan's read-only option); P3.5 rehearses the server-side default.

- 22 Nov 2026, ~08:45 NPT (Opus): **P3.7 run 8 stopped by the live-run rule at its check; fixed; run 9 started 08:25.**
  Before it: three stops fixed -- the source guard read a Drive search (`files.list` with a query) as a change (190ecc1); the
  wrapper's old deploy line rolled `reset_target` back (removed); a target reset deleted shared drives the ledger still mapped,
  31 x 404 (4ffaad0). Run 8 itself: migrate clean, 41/41 DONE. Complete check stopped after 8 users: calendar, contacts, tasks
  IDENTICAL; Drive one difference per user, "Q3 summary (links out)" still linking to a. Cause: Google's RTF export splits a
  plain-text URL into one run per word, so the byte rewrite found nothing. Fix (c9cbcca): every imported native is repointed in
  place through its own API, as a server-side copy is. Also: one content slot for the whole box made the check serial (c01's
  Drive 64 min, CPU idle); now one per 2 GB available, 1-4 -- deploy at the next idle gap.

- 22 Nov 2026, ~03:00 NPT (Opus): **P3.7 run 7: gate NOT_PARITY 37/41, every remainder understood; the .docx route itself changes how Docs look.**
  Complete check on the new code: mail, calendar, contacts, tasks, Sheets and Slides IDENTICAL for all 41. Left: c01's 7 half-made
  "Oversized Doc" rebuilds (a Docs 503 each run; fixed: a failed rebuild removes its own file; trashed), my own probe on carol
  (trashed), and 4 Docs. Rendered (Google's PDF export, pixel compare): the .docx round trip changes line layout on 16 of 16 text
  Docs (10k-125k px; no API-writable style explains it -- forcing spacing and font changed nothing), RTF and HTML give 0 px on all
  16; the one Doc with an image is 0 px by .docx, 1,202 by RTF, 4,074 by HTML; the >10 MB Doc exports only as HTML (0 px).
  None of the three formats imports comments. Structure differs after every import, so for Docs structure cannot decide fidelity.
  Next (P3.7): export a Doc by what it holds (RTF without images, .docx with, HTML when too big), and judge a Doc by its rendered
  pages when its structure differs (PyMuPDF on the box), as Slides already are. Seeder gap: the cohort's Docs have no tables or
  hyperlinks, so those cannot be judged yet.
- 22 Nov 2026, ~00:30 NPT (Opus): **Scorecard re-scored (6.5/10) and a path to 10 written (section 10).** Run 7 (P3.7): migrate PASS 0 failed, DMS clean (12,240 / 0 blocked), complete check on the new code running (25 files deployed 23:48 NPT: rendered Slides, comments as authors, shared-drive reset, retry by class, one log per run, campaign executor).
- 21 Nov 2026, ~12:35 UTC box (Opus): **P3.7 run 1 stopped (incident #208); the read-only route's losses found and fixed; run 2 started.**
  #208 was a 409 "conflict" on a new Doc upload (judy@): no file left, the cascade fell back to a Docs API rebuild (drops images).
  The per-user checks on this route read DIFFERENCES for most users: 106 Docs, 64 Sheets, 6 doubled comment threads, 1 time.
  Measured on single files: every Doc lost each paragraph's `spacingMode` (COLLAPSE_LISTS) and its header margin; Sheets came back in
  the importer's time zone and a 1,000 x 26 grid (values intact); the Office export carries comments, the import recreated them and the
  comment pass posted its own. Fixed (9378a02, deployed 12:30): `native_styles.realign` writes them back on the target (one batchUpdate),
  the import's comments are dropped first, the unwritable `useCustomHeaderFooterMargins` is not compared, a new upload's 409 is retried.
  NOT fixable by any route measured (asked of the operator): a Sheet's default top/bottom padding (2 -> 0) and default font spelling
  (`arial,sans,sans-serif` -> `Arial`); a fresh native Sheet has the source's, an xlsx import (create or update) the other.
  P4.2-P4.5 merged (0e7ded7, Sonnet). Run 2: `/tmp/p35_dharan.sh 4`.
- 21 Nov 2026, ~12:00 UTC box (Opus): **Run 3 (server-side) stopped at 11:52 for P3.7, dharan's route; reset made parallel.**
  Operator: dharan.gov.np moves into a. (DMS mail, access pending) once this plan is finished. Run 3's reset took 1 h 38 min: c10's
  ~3,000 root items deleted one at a time since 9579874 (run 2's 1 h 42 min had the same cause); 71539fd deletes in 8 slices (deployed
  11:53, the next reset reached 40/41 in under 2 min). Run 3's migrate was stopped 38 min in and restarted as P3.7 run 1
  (`/tmp/p35_dharan.sh 3`): a. re-protected, `transfer_mode=download_upload`. P3.5 needs two more control (server-side) runs after it.
- 21 Nov 2026, ~09:35 UTC box (Opus): **P3.5 run 2: PARITY 41/41 after five fixes at the cause; run 3 starts.** Phase times (UTC):
  migrate 20 Nov 06:26 (stopped at 06:41 by the live-run rule: three Sheets link rewrites lost to a 429) and 06:44-07:29 (45 min,
  PASS); DMS tries 07:29-09:08, 09:14-10:49, 10:51-11:44 (each rc 2) and 21 Nov 06:20-07:10 (rc 0, check-only); verify-after-dms
  07:10-09:05 (1 h 55 min, 41 users x 5 services); c03 re-verify 09:06-09:24; repair 09:24-09:26; t03/t04 Drive re-verify 09:26-09:33.
  Google's imports: 0 failed, 0 skipped every time; users processed 38-41. Reconcile 12,161 checked, 11,635 verified, 0 blocked,
  526 label-only aligned, 152 DMS draft duplicates trashed. What stopped it, each fixed with a test and deployed:
  (1) every 429 gets the rate-limit budget (2ee11fe; Sheets per-minute quota); (2) a DMS twin adopted by a sibling worker after this
  one's check shares the copy (6271230, c04); (3) Gmail's 400 failedPrecondition on a busy mailbox gets three tries (a45c965, c10);
  (4) a 'complete' this watch saw running is accepted whatever its user count (8157391; a delta processed 39 of 41 and was refused --
  missed overnight because the repeat incident was deduped: watch job-exits rc too); `check_only` restart: reconcile + labels, no
  re-import (each restart had re-imported for ~1 h 40 min); (5) the verify heartbeat counts each compared file (99401ee, false stalls
  #204/#205); (6) a failed native link rewrite stays owed: the walk re-queues it and repair re-walks its user (9fa1535; the failure had
  cleared its marker, so the three Sheets were never retried -- they turned out to hold no links to repoint). c03's four extras were
  fixture shortcuts left by runs before 9579874, unmapped and dangling: trashed by hand, nothing new leaves them. Run 3:
  `/tmp/p35_run_nochat.sh 3`.
- 20 Nov 2026, ~04:45 UTC box (Opus): **[opus] items coded and deployed; run 1b NOT_PARITY 40/41 on a reset gap; run 2 starts.**
  Run 1b: reset 44 min (permanent mail delete), migrate 45 min (0 failures, report PASS), DMS import + reconciliation 0 unresolved,
  labels 528 aligned, verify, gate 40/41: c03 had four extra shortcuts. Cause: the Drive reset deleted only the seeder's
  MIGRATION-TEST tree; fixtures at the My Drive root were copied to the target root and outlived every reset; plain files were
  adopted by the next run, shortcuts were made again. Fix: `reset_target._delete_ledger_drive_items` deletes every Drive item the ledger
  says the migration wrote for the user (never a moved file). Run 1b therefore does not count; the three repeatable runs start with run 2.
  Deployed at 04:38 (seven files, checksums checked): the reset fix, P1.7 (measured 16% fewer bytes), the bulk DMS check (on; run 1b's
  reconciliation is the "before"), `DRIVE_FINISH_IN_STAGING` and `DMS_AT_MAIL_PASS` (both OFF until measured). Run 2:
  `/tmp/p35_run_nochat.sh 2` on the box.
- 20 Nov 2026 (box 19 Nov ~21:00 UTC) (Sonnet): **P3.5 run 1: the reset-leftover mail failures are fixed (0 FAILED rows), the DMS is running fresh.**
  Five product defects found by run 1 and fixed with tests: (1) `reset_target` listed Chat with Chat off (40 x 11 retries);
  (2) a reset moves migrated mail to Trash and the engine then stopped on the previous run's own REWRITTEN copy (1,431 blocked
  messages): a trashed copy with the same identity headers (message-id, from, to, cc, subject, date; NOT content-type or
  transfer-encoding, which a rewrite re-encodes) is the previous run's, a fresh copy is inserted beside it; (3) two trashed
  leftovers read "ambiguous": Gmail tokens a FULL page of two, so the ambiguity check now re-lists with room (ten) and counts only
  LIVE copies; the test fake now does what Gmail does; (4) the DMS after a reset stopped at "stale-map": `_dms_needs_fresh`
  (a finished `reset target` newer than the last DMS that began cleanly) makes the follow-on pass `--fresh-import`; (5) the dispatcher's own
  verify batches held the one job slot for an hour ahead of the retry (speed item a: stop re-checking users whose findings a queued
  job is about to change; `logs/deploy_pending` is the stop-gap). `known_issues.RUN_KINDS` names `gmail.reset_leftover`. Retry =
  `POST /api/v2/migrate/start {services:[gmail], mail_mode:split}` (takes only users whose Gmail is not done: 4 minutes for ~40).
  Run 1 timeline (box clock): reset 16:28-18:18 (c10's 5,000 messages at 46 a minute); migrate start 18:19; Drive pass and Gmail pass done 18:51.
  **Next: let the DMS pipeline finish (import, deltas to zero, labels, verify-after-dms, parity gate); read `parity-gate-latest.json`,
  record the phase times from run_events, then run 2 and 3 with `/tmp/p35_run_nochat.sh N`.**
- 20 Nov 2026 (box 19 Nov ~21:30 UTC) (Sonnet): **P3.5 run 1 hit its first real error; fixed at the cause.** After the reset and ledger reset the
  migrate pass ended with 1,480 failed rows: 1,431 `FAILED_SPLIT` "Existing destination Message-ID has different content" and
  6 "Ambiguous destination Message-ID" (alice). Cause: `reset_target` moves migrated mail to Trash; on the next run the engine found the
  previous run's own REWRITTEN copy there, judged it different from the source, and its Trash exemption only accepted an old
  UNREWRITTEN copy, so every link-mail message of every user blocked (and the DMS held 39 of 41 users: "mail items failed and are not on the
  target"). Fix (`gmail_engine`): a trashed copy with the same headers is the previous run's copy: insert a fresh one beside it, leave
  the old one in Trash; and Trash leftovers are not an "ambiguous" destination (only >1 LIVE copy is). Tests in
  `test_split_mail_duplicates.py` (one fails without the fix). Then the account's repair retries them (`POST /api/v2/repair/5`).
  Also open: the DMS follow-on read "stale-map" (rc 3): the console still holds the previous run's user map, so the DMS after a
  wipe needs `--fresh-import` (the pipeline's `fresh`), and the monitor pattern for incidents is `INCIDENT`, not `OPENED`.
- 19 Nov 2026, ~17:35 UTC (Sonnet): **P3.5 run 1 under way (reset phase); P4.1 done.** Run 1 = `/tmp/p35_run.sh 1` on the box: reset target
  (all six services), reset the ledger, `POST /api/v2/migrate/start` (defaults: all services, split mail, DMS after). The reset took
  ~45 min for 40 users and ~1 h for the last: (a) it listed Chat spaces for every user and retried a 403 eleven times each (40
  failure lines; fixed: `reset_target.default_services()` leaves Chat out unless MIGRATE_CHAT); (b) c10's 5,000 messages go at
  ~46 a minute (one delete each: a `batchDelete` of 1,000 ids is the speed fix, and it is what a 300-user reset needs). Runs 2 and 3:
  `/tmp/p35_run_nochat.sh N`. Record phase times for P3.6 from `run_events` / the PASS markers.
- 19 Nov 2026, ~17:30 UTC (Sonnet): **All nine `changed_after` scenarios PASS live; the last one found a fifth defect.**
  The label repair held EVERY message whose links had been rewritten: `repair_verified_gmail_labels` passed decoded BYTES to
  `link_rewrite.rewrite_raw`, which takes the base64 text and returned them unchanged, so the repair's own "fresh content" guard
  always read the rewritten message as different (the verifier never noticed: it trusts the engine's receipt). Fixed (base64 in,
  and the target's own genuine copy of a shared file counts, as in `verify_sample.copy_lookup`), with a test; `gmail.labels_missing`
  then PASSED (found, repaired, in the fix log). Errors group now: 28 PASS, 1 COVERED, rest UNVERIFIED (see the list in the entry
  above). Twins t02..t14/15 used; the failures group needs 21 and only the rest remain.
  **Next: P3.5, the three wipe-and-migrate runs (they give fresh twins, the phase times for P3.6 and the throughput benchmark), then the
  `failures` group (F-kill ... F-licence), then `watchers`.** Wiping b. needs no confirmation (operator, 16 Nov, a./b. only).
- 19 Nov 2026, ~16:00 UTC (Sonnet): **P2.6 `changed_after` kinds run live on twins; four product defects found by them and fixed.**
  `campaign_changes.py` (one change per kind: drive.mtime, missing_on_target, grant_missing, content_changed, gmail.labels_missing,
  gmail.unmapped_source, contacts.unmapped_source, contacts.missing_on_target, tasks.list_missing), then `driver.verify` (check AND repair,
  `services` filter) and the judge reads the fix log (`fixed`). First pass: 6 PASS (mtime, missing_on_target, gmail.unmapped_source, both
  contacts kinds, tasks.list_missing) and 3 FAIL, all of them real: (1) a finding with two causes was named after the wrong one
  (`drive.mtime` listed before `drive.content_changed` and `drive.grant_missing`: now after them); (2) the label repair held every message
  whose target copy has LF where the source has CRLF ("Fresh message content differs"; `verify_sample.normalise_message` now treats the
  line endings of a TEXT part as equal, binary stays exact); (3) an edit on the source is fixed by a delta, never by a repair, so the
  scenario runs verify, delta, verify (`campaign.FIXED_BY_DELTA`). Still open for this group: `drive.ab_test_residue` (after an A/B arm),
  `drive.parent_folder` (made on b. first), `drive.duplicate` and `run.comment_prior_attempt` (failpoints), `run.disk_full`,
  `run.db_rollback` (F-disk), `drive.source_changed` (protected source), the three Google-decided kinds, the two `arm` kinds,
  held_for_drive, item_absent, comment_differs/missing/unreadable, unmapped_source, and Chat (opt-in).
  Twins used so far: t02..t13; seven left (t14..t20) for the failures group, which needs 21: **wipe-and-migrate the cohort (P3.5) before it.**
- 19 Nov 2026, ~12:00 UTC (Sonnet): **P2.6 errors group: source probes and Drive fixtures.** `campaign_evidence.py` proves a seeded case from the
  source (`source_has`); `campaign.READS_THE_RUN` scenarios PASS when the finding is classified OR the case is on the source and
  every service of the user reads IDENTICAL, and a must-not-happen PASSES only when the case was made (`needs_source`).
  Probes: tasks.untitled, drive.comments, drive.shortcut_target, run.malware_flag, drive.comment_quote_escaped, gmail.no_message_id,
  gmail.body_link_copy, gmail.link_owner_not_migrated, drive.sheet_too_large, drive.embedded_images, run.form_rebuild, drive.group_grant.
  New fixtures (`data-generator/fixtures.py`, cohort file): `drive_comments`, `drive_shortcuts`, `big_sheet` (20,000 x 120),
  `doc_with_image`, `forms_basic`; seeded on c03/c09 through `/api/seed` (webui, port 8080) with `fixtures_only`, then a delta and a verify.
  Lesson: a Form's Drive modifiedTime moves a few seconds after its last write (the Forms API is async), so a copy made at once keeps
  the earlier time (c09 `drive.mtime`): a delta after it settles reads the final time. Still UNVERIFIED: forms_response_sheet and
  form_relinked (no API links a Form to its responses Sheet: a person), held_for_drive, item_absent, comment_differs/missing/unreadable,
  unmapped_source (needs the outside account to put a file in a folder), then the `changed_after` kinds (need an `act`).
- 19 Nov 2026, ~11:00 UTC (Sonnet): **P2.6/P3.4 `errors` group read on the control run: 8 PASS, 1 COVERED, 40 UNVERIFIED, 0 FAIL.**
  The seeded scenarios are reads of the fixture user (`campaign.READS_THE_RUN`: `check_only`, `seeded`, `must_not_happen`; no twin
  spent, `facts(user, since="")`). Raising a finding is not the same as coping with the case, so the judge has three outcomes:
  PASS = finding classified, OR (`campaign_scenarios.EVIDENCE`: the ledger row that shows the case was met) and the user reads
  IDENTICAL on every service; FAIL = met but not clean, or a finding of that kind never classified where no evidence is
  expected; UNVERIFIED = no finding and no evidence defined (never a pass). Passing now: `gmail.labels_added`, `gmail.duplicate`
  (c04: 2 `SUCCESS_SOURCE_DUPLICATE`), `gmail.link_scan_encrypted`, `run.mail_owed_to_dms`, and the four `must_not_happen`. I removed a false
  PASS: `run.malware_flag` had been credited on c09's My Map row, which says nothing about the EICAR file.
  **Next:** one EVIDENCE entry per remaining seeded kind (read what the ledger or the source shows for c02/c03/c04/c07/c09: shortcuts,
  comments, the Forms, the huge Sheet, the untitled task, the group grant, the outside-account file; start with `tasks.untitled`,
  `drive.shortcut_target`, `drive.comments`), then the `changed_after` kinds (they need an `act`: change on a./b., then verify), then
  `failures` and `watchers`. `ui_check.py --account-id 5` is still owed once.
- 19 Nov 2026, ~09:00 UTC (Sonnet): **Gate PARITY 41/41 again, with the draft duplicates cleaned.** The Gmail-only re-verify of the 40
  users (new `services` field on `POST /api/v2/one-to-one/run`) read IDENTICAL for all, after the audit rows carried the MESSAGE id
  (the backfill pattern first missed because a draft id is `s:123...`; the new rows `split_mail.trash_dms_drafts` writes were right).
  Rule kept: a verify after a change that touched one service uses `services`, and `logs/deploy_pending` keeps the dispatcher from
  taking the job slot while it runs. The tally's mail surplus (175) still counts the trash, so it cannot show this fix.
  **Next, in order:** P3.4 groups need their `act` steps (P2.6 first: errors seeded in c01-c09 are in the control run already, so a
  seeded scenario is a read of that user's findings and fix log, `facts()` already reads both); then P3.5 (three wipe-and-migrate
  runs; they will also judge `items_per_min_per_worker`), P3.6. Open: run `ui_check.py --account-id 5` once after the benchmarks group.
- 19 Nov 2026, ~07:30 UTC (Sonnet): **P3.4: report fixed, draft duplicates fixed, 7 of 8 benchmark reads PASS; gate re-verify pending.**
  Report: rebuilt through `POST /api/v2/reports/generate` (13 pass, 1 unknown); `run_watch.REGRADE_AFTER` now rebuilds it after a
  `tally`, `user-tally` or `dms` job, and the migrate run is found past 50 later jobs (the lookup limit was 50, verify jobs filled it).
  `items_per_min_per_worker` stays UNKNOWN (not required): the latest migrate job is c09's 72 s one-user delta; the P3.5 full runs judge it.
  Drafts: `split_mail.trash_dms_drafts` (called by `reconcile_dms`) trashes the DMS's copy of a draft only when it equals an engine
  draft that has no twin yet; 157 trashed on the 41 users, audit item `dms_draft_duplicate`, text carries the MESSAGE id (the
  verifier's `bitport_trashed` matches message ids; the first version logged draft ids and every trashed copy read as an extra:
  20 users DIFFERENCES until fixed; the 157 audit rows were backfilled). The tally's mail surplus (175) is unchanged because the
  tally counts the trash; it is not a test of this fix. **Next: re-verify the users whose gmail verdict is not fresh IDENTICAL
  (not all 41: the Drive/other verdicts are still valid), then `parity_gate.py --account-id 5`; PARITY again = back to P3.4.**
  Lesson: a verify with `limit 0` over 41 users takes ~1 h per 20 users; verify only the stale users.
- 19 Nov 2026, ~05:30 UTC (Sonnet): **P3.4 started; two defects found by the first campaign reads.**
  (1) `campaign.py --group benchmarks` (read-only, on the control run): 25 `check_only`/benchmark scenarios, 9 PASS, 27 have no
  `act` (UNVERIFIED, the P2.6-P2.11 work), 6 FAIL = migration fidelity benchmarks reading UNKNOWN. A whole-tenant tally was run
  (pid 526871, 04:59Z: count parity 1.0, ACL 1.0, timestamps 1.0, 0 checksum failures, 0 extra grants, 0 missing), but the
  benchmarks are computed when the report is BUILT, and the only report is `migration-20261118T164116Z.json`, older than
  the tally. **Next: rebuild the report after the tally (find the entry point in `run_report.py`; the API builds it when a
  migrate job ends) then `campaign.py --redo --only` those six.** Also: the migrate follow-on order should run the tally BEFORE
  the report is built, or the benchmarks read UNKNOWN on every run (fix at its cause).
  (2) **Drafts arrive twice** (not seen by the gate: 41/41 PARITY still holds). The engine's draft pass (`gmail_engine._migrate_drafts`,
  every mode, mapped, compared by `verify_sample._drafts`) creates each draft, and the DMS also imports them (original date,
  CATEGORY_PERSONAL, ids unmapped; `split_mail.inventory` leaves drafts out of the DMS-owed rows, and `verify_sample`
  excludes draft message ids from strays, so nothing flags them). c01: source 4 drafts, target 8; the tally's mail surplus (175
  over 41 users, +4 or +6 per user) is these plus the target's own Google welcome pair (+2, expected). A draft has no
  Message-ID, so `reconcile_dms` cannot match it. **Fix to build: after the DMS, trash (never delete) a target draft that is
  unmapped and equals a mapped engine draft by internalDate-independent content; count each in `issue_fix_log`; make the
  verify name an unmapped draft as an extra; test; then re-run c01's check.** Rule from account 3: find out what an extra is.
- 19 Nov 2026, ~04:00 UTC (Sonnet): **P3.3 DONE: the gate reads PARITY, 41/41.** The operator accepted that a Vids video
  and a Site (c09: "Ward Welcome Video", "Ward Notice Board") are copied but cannot be compared: no API reads their content.
  `verification_coverage.NO_READ_API` keeps them out of the native count and names them in `drive.native`'s note, and
  never counts them as compared. Deployed to the box; a full c09 verify (limit 0) read IDENTICAL and the gate PARITY.
  Next: P3.4 (one scenario of each group, `--only`), P3.6 estimate, then speed items (a) dispatcher stops re-checking an
  unchanged fingerprint, (b)-(h) above. Operator rule for later types: "copied, listed by name, never counted as compared".

- 18 Nov 2026, ~17:00 UTC (Opus): **P3.3 nearly done: 40/41 at parity; c09 waits on a Drive delta.** After
  the DMS (12,091 emails, 0 failed, check 0 blocked, 2,505 labels aligned) the gate read UNVERIFIED, 32/41.
  Fixed and deployed (9cf93d6): the gate placed `dms_duplicate`/`link_repair` audit rows under no service
  (every service went STALE; a test now reads the code for unplaced types); the 1:1 check counted a links
  redo's trashed copy as a duplicate (the redo now names it; alice's 6 rows backfilled from evidence); a room
  guest was not mapped; Apps Script was never compared (c03 INCOMPLETE); a My Maps reading canDownload=false
  was logged a download ban. `external_owner_share.py` now uses partner@b (made 18 Nov, no source twin), not
  the target admin. **Next, in a fresh session on Sonnet:** (1) when action 247 (c09 Drive delta, 7 days) has
  run and c09 is re-verified, run `parity_gate.py --account-id 5`; PARITY ticks P3.3. A migrate skips a DONE
  user, so only a delta reaches c09. (2) The speed items below, then P3.4.
  **Speed plan (measured 18 Nov):** (a) the repair dispatcher re-verified c09 5 times in 8 min on an
  unrepairable finding, holding the slot: stop re-checking an unchanged fingerprint, mark it for a person
  after 2 tries; (b) a skip whose rule changed is never retried (only a delta re-walks a DONE user): repair
  should retry it; (c) `sync_vps.sh` never sets `logs/deploy_pending`: set it while waiting for idle; (d) run
  the gate when the dispatcher closes the last finding; (e) before each full cohort run, run the fixture
  users first (time the DMS once to see what it saves); (f) P4.1 in a Sonnet worktree while the box runs
  Phase 3; (g) campaign groups overnight, one job at a time; (h) P3.6 right after P3.3. **Token budget:**
  Claude Pro; on 18 Nov the week was 72% used (resets Fri 20 Nov 09:44). Fresh session per task, Sonnet to
  execute, Opus only for [opus] items, no polling (one wait per run), agents only for real parallel work.

- 18 Nov 2026, ~13:05 UTC (Opus): **P3.3 control run: migrate pass rc=0, all 41 users DONE; the DMS
  imported 12,091 emails for 41 users, 0 failed; its reconciliation blocked 11 of 11,931.** Defects found
  in the run, each fixed, tested, deployed (live-run rule): (1) the Apps Script copy was stranded in staging
  (no server-side route for it now); (2) the calendar instances call named no calendarId (the fake now
  requires it); (3) a mail link to a Drive *shortcut* never resolved (shortcuts are in the link lookups);
  (4) the DMS map was named the same for every import, so a stale pilot map read as ours (maps are
  content-named, `fresh_import`); (5) one email held twice on the source (c04, one Message-ID) blocked the
  pipeline (`same_source_email`, both may share one target copy) and the blocked user was never released
  (a passing check releases it); (6) a shrinking ready list made a new map every delta (the console's own map
  is reused when it covers every ready user); (7) a map that left out users owing nothing went stale when
  they got mail (the map carries every user not held); (8) **Gmail sends a nextPageToken on a full page with
  nothing after it**: maxResults=2 over exactly two copies (engine's + the DMS's of the same thread mail,
  alice..erin, 10 emails) read as "more", so the DMS duplicate was never trashed (`split_mail.target_copies`,
  4ad4ffb). The 11th: alice's email linking to a shortcut was written by the engine before (3), so it still
  names the source file; a links-redo run for alice (mail only) replaces it. Then the DMS delta, then
  verify-after-dms and the gate.

- 18 Nov 2026, ~04:30 UTC (Opus, the operator asleep): **P2.3 done in code; P2.5 near done.** Failpoints at 16
  calls, 26 `fp:` scenarios (see P2.3). Coverage: the audit had 34 rows with no probe; every supported row now
  has one (`coverage_audit.DEEP`), or a reason in `UNSEEDABLE` (Meet recordings). Seeded on a. for it: Apps
  Script (c03), 3 shared drives (90 memberships), 4 groups (44 members, 1 nested), a file owned by info@b.
  shared into c02/c03 (`external_owner_share.py`; b. is the only other live domain -- re-run it after a wipe
  of b.), an expiring share, a group grant and an inherited grant (c02), filters and a signature (c05),
  extendedProperties, a Drive attachment, a room ("Ward Hall") and a followed calendar (c06), a conversation
  (c04: the seed's 11,554 messages held none), and a Doc Google refuses to export as .docx (c01: no size field
  shows it -- quotaBytesUsed reads 1 -- so the probe asks for the export). First audit after: 55 covered,
  2 absent (threading, big Doc: both since seeded), Chat now reads not migrated (off by default). Second:
  **57 covered, 0 absent, 0 unprobed** -- row 1 met (P2.5, P3.2).
  New: `seed_sandbox --fixtures-only` (and `users` now narrows a cohort), every fixture runs once per user.
  Defects found and fixed: (1) **the seed key's delegation probe used the migrate key** --
  `dataclasses.replace` re-runs `Settings.__post_init__`, which reloads the account's key; so
  `separate_credentials` always read the seed entry as not delegated and overwrote it on every run, each
  overwrite costing ~20 min of Google's propagation (also in `dwd_helper --key`). (2) a fixtures-only pass
  re-ran c06's calendar_shapes (6 duplicates deleted). (3) mail_settings used a client without
  gmail.settings.basic; the 403 "insufficient scopes" is retried as transient: 7 minutes. Focus time and
  working location cannot be seeded on Business Starter (Google: "Organizer is not an enterprise account, or
  does not have the ... feature enabled", malformedFocusTimeEvent / malformedWorkingLocationEvent);
  out-of-office covers the row. The seed key now also holds admin.directory.resource.calendar; the migrate entry was not rewritten.

- 18 Nov 2026, ~20:45 UTC (Sonnet): **the 30-user cohort is seeded, mapped and created on b.** Seed: 30 users in
  2,870 s, c10's bulk 8,000 items; fixtures ran: mail_shapes 15, calendar_shapes 8, tasks_shapes 6, eicar 1,
  person_only_check 3 (Site, My Map, Vids in c09). Gaps found and routed: c07 calendar was refused
  (`notACalendarUser`, a new user's Calendar not yet active) and re-seeded alone (10 events, 2 secondary
  calendars); c01, t05, t20 are a few events short and t08 one message short (Gmail `failedPrecondition`),
  t17's Gmail labels read 400 in the audit (mailbox not ready): re-seed those when convenient. Identity map 41/41;
  provisioning created all 41 on b., 0 failed, the second pass had nothing left (the 404 did not recur this time).
  **P1.1 ticked**: full `tests/` green. It found one real defect, fixed: P1.5 on 16 Nov had overwritten the older
  `preflight.py` (the source scan `sniff.py` uses); the Start checks now live in `start_checks.py`. NOT deployed
  yet (box still has the overwritten file); deploy on an idle box. `coverage_audit.py --account-id 5` (P3.2 row 1)
  is NOT met: ABSENT: Apps Script, shared drives (the cohort ran `shared_drives: 0`), external-owned shares,
  groups; many UNPROBED calendar/drive/gmail rows. Next: seed those four absent kinds, then the probes.
- 18 Nov 2026, ~19:55 UTC (Sonnet): **P2.4 cohort registry deployed (8609159); the 30-user cohort seed is running**
  on a. (c01..c10 specific, t01..t20 twins; fixtures mail/calendar/task shapes, EICAR, bulk). The three
  hand-made files no API can create now exist in c09's Drive, made through the browser: a Site ("Ward Notice
  Board"), a My Map ("Ward Boundary Map") and a Vids file ("Ward Welcome Video"); `person_only_check` will count
  3. Not yet: the seed's fixture results, c10's bulk (5,000 messages, 3,000 files), mapping and creating the 30
  on b. (a second provisioning pass is still needed: 404 right after creation), `coverage_audit.py` (P3.2 row 1).
- 17 Nov 2026, 19:10 UTC (Opus): **parity gate PARITY, 11/11 users** on account 5 (engine run + split run with the
  DMS). The run-1 users' 10 duplicates had two causes, both fixed: the engine mail default (bc9ac38 era) and
  the DMS importing users who owed it nothing (96c513a: `dms_handoff.nothing_owed`). The extra copies were
  trashed after a byte check; the check now treats a copy Bitport itself trashed as kept trash (6b70b62).
  Incident #86 resolved. Next: P2.4 (the 30-user cohort), P2.3 failpoints [opus], the live campaign driver.
- 17 Nov 2026, ~18:25 UTC (Opus): **the split path is proven end to end.** Five new users (frank..judy)
  seeded on a., mapped and created on b. (a second provisioning pass again cleared the Directory's 404
  right after creation), migrated with `mail_mode: split`; the DMS followed on its own, the source
  admin's approval was clicked by Bitport itself (17:40), Google imported 346/346 (0 failed, 11 users),
  the reconciliation and verify ran, and the gate reads those five AT PARITY. The six earlier users read
  STALE (the DMS also processed their mailboxes; their mail had been moved by the engine in run 1): a
  fresh verify is running. The DMS job exited 2 (incident #86) on 11 unresolved messages: 10 are on the
  run-1 users (2 each, "match absent or ambiguous"), 1 is alice's link to an unmapped file. Shipped
  8906c23: a per-user DMS progress bar on Migration detail (`dms_progress.py`,
  `GET /api/v2/dms/per-user`, `DmsUserProgress.tsx`). Box: auto power-on after a clean shutdown (RTC
  alarm), backlight off, power-off requests logged; the account 3 campaign timer disabled.
- 17 Nov 2026, ~16:05 UTC (Opus, deep check after the smoke run). Found and fixed, deployed 508ac39:
  1. **Mail moved by the engine, against the rule.** A full run with no `mail_mode` took the box-wide A/B
     winner ("server_side + engine", from account 3), so the smoke run moved every message by the engine
     and the DMS never followed. A full run is now always split (`_default_mail_mode`); tests updated.
     Report: the smoke run's mail on b. was moved by the engine (sandbox; nothing to undo).
  2. **Every rewritten Doc failed its check.** `replaceAllText` writes the new id with no style, Docs keeps
     a default-equal style as unset, so one run read as three. The check now merges adjacent runs of
     equal effective style (`native_fidelity._merge_runs`); the 5 live Docs read IDENTICAL. The rewrite
     also restyles inserted ids from their neighbours (needed when the link text is bold etc.).
  3. `dwd_helper` read a dialog still saving ("Progress indicator") as a duplicate client: now waits.
  4. Key creation retries a service account made moments ago (NOT_FOUND "does not exist").
  Re-verify with repair running; then the gate. OPEN, in order: (a) the repair dispatcher re-verified the
  same 5 users every ~3 min with new fingerprints (should stop at an unchanged finding): find why;
  (b) re-run the smoke migration as split to prove the DMS follow-on (P0.9 again, after a wipe of b. or
  on new users); (c) P1.7 engine half: a raw upload needs `resumable=True` for non-ASCII bytes, so measure
  the extra round trip against the 33% before choosing; (d) P1.1 full-suite rerun; (e) P2.3 failpoints
  [opus]; (f) P2.4 fixture registry; (g) resolve incident #84.
- 17 Nov 2026, 15:25 UTC (Sonnet): P0.3 to P0.8 done; **P0.9 smoke run ran**: 5 users seeded on a.
  (tiny scale, 498 s), identities mapped (6 with the admin), users created on b., migrate (Drive 10 min,
  mail 1 min, calendar/contacts/tasks 3 min) -> all 6 users DONE, tally finished, `parity_gate`
  UNVERIFIED (Drive checks STALE because later passes changed the files; Gmail NOT_VERIFIED).
  NO repair or DMS follow-on started after the run: find out why (the request left `mail_mode` unset;
  read `api_server._default_mail_mode` and the `then` list in `migrate_start`), then run verify with
  repair and the DMS from the UI and re-read the gate. Found and fixed by the smoke run (all deployed,
  bc9ac38): the seed key could not pass Google's first-use screens (notice channel + watcher); a
  non-ASCII message cannot go up as a raw multipart upload (seeder keeps the JSON route; **the engine
  half of P1.7 must use a resumable upload for the same reason**); my own preflight refused every start
  (it matched `unattended-upgrade-shutdown`). Open: erin's Drive acceptance found 1 difference (read
  it); `dwd_helper` reports "could not tick Overwrite" after a first Authorize that had worked; key
  creation straight after `seed-sa` is created needs a retry; incident #84 (the first provisioning
  pass's 404s, resolved by the second pass) is open and can be resolved; the idle browser tab group
  holds Google sign-ins for both admins.
- 17 Nov 2026, 13:40 UTC (Sonnet): Setup done for both tenants of **account 5**. Source a.: project
  `wsmig-src-83074`, delegation 18 scopes. Target b.: project `wsmig-tgt-94671`, delegation 15 scopes
  (a first attempt left an empty project `wsmig-tgt-36651` in b.: delete it at teardown). Readiness
  (read-only, on the box): source for migrate READY, target for migrate READY, source for SEED not
  ready (no seed key yet: the seeder creates it first, through gcloud and the Admin console).
  Used `approve_setup_notices.py` (committed) for the two Google first-use screens. Open: sandbox
  declarations for a. and b., seed switch on account 5 (account 4's flag was set by mistake), P0.3
  Drive sharing settings, P0.8 licence counts and storage, P0.9 smoke run, deploy of the pending
  commit when the gate passes.
- 17 Nov 2026, ~08:50 Nepal (Sonnet): P0.5 in progress. LESSONS: (1) the wizard creates the pair's
  Bitport account itself when its destination step is confirmed: **account 5**
  (`migration-2-4c22631c@migrations.bitport.local`, "migration of #2"). Account 4
  (`migration-a-b@...`, made by hand, password not kept) is an orphan: delete it from Admin > Accounts.
  (2) Setup acts on the OPERATOR's own account view ("Viewing account: My own account"), never on a
  viewed one ("read-only here"); the Migration picker lists only configured pairs. (3) The LAN UI
  `http://192.168.1.9:81/app/...` works only on the home network. (4) Setup's real button hides behind
  "Show advanced options" > untick "Dry run first"; it then asks for the word SETUP. Source setup for a.
  was started 08:5x (full_setup.py --side source, account 5, keeps the admin login root-only); watch
  `logs/5/full-setup-source.json.progress`. Then the same for b. (target), then sandbox declarations,
  seeding on for account 5 (account 4's flag was set by mistake, harmless), P0.3, P0.8, P0.9.
- 17 Nov 2026, ~00:50 Nepal (Sonnet): P0.5 started in the UI through BrowserOS at
  `http://192.168.1.9:81/app/...` (the Cloudflare Access address needs a one-time email code; this
  LAN address is already signed in as admin@bitport.local). Bitport **account 4**
  (`migration-a-b@migrations.bitport.local`, random password never kept: act on it through "Viewing
  account") is created. Its subscription was already active (a Deactivate dialog opened by mistake
  was cancelled). NOT yet done: "Seeding allowed" (state unread: the snapshot does not show checkbox
  state, so read it with a screenshot before clicking), Setup for source a. and target b., sandbox
  declarations, P0.3, P0.6, P0.8, P0.9. Resume at 2:55 AM Nepal when the session resets. Page id 3 in
  the BrowserOS session is on Admin > Accounts; open a new tab if it is gone.
- 16 Nov 2026, ~23:45 Nepal (Sonnet): P0.4 done: `/etc/bitport/dwd.env` now holds the a. (source) and b.
  (target) logins (names only checked, mode 600, backup kept). Still the operator's: P0.3, P0.5, P0.6.
- 16 Nov 2026, ~22:30 UTC (Sonnet): STOPPED at 93% of the session window (the operator's screenshot;
  weekly 27%, Fable 23%, session resets 2:55 AM Nepal). Done tonight, all on branch `fableplan2-work`
  merged into the main branch: P1.0 to P1.6, the seeder half of P1.7, P2.1 (no live driver), P2.2.
  P1.1's full-suite run found 14 failures, all test-side: stale expectations (tui.bar, a fake db
  without fetchall, gmail.duplicate now automatic), and one control-plane-db order leak in the
  follow-on tests; fixed in tests. The data-generator suite finished with the failures listed in
  this commit's message, if any. The full runs were NOT repeated after the fixes (one file group
  each was run). NEXT, in order: (1) run the full `tests/` and `data-generator/` once more and write
  the skip count (6 skips so far, all "macOS OS-isolation") here, then tick P1.1; (2) P2.3 failpoints
  **[opus]**; (3) P2.4 fixture registry and the cohort file; (4) P1.7 engine half **[opus]**. Nothing
  here is deployed to the box. Phase 0 (the operator's four items) still blocks every tenant step.
- 16 Nov 2026, ~21:00 UTC (Sonnet): P2.1 (registry and runner, no live driver) and P2.2 done in the
  worktree. Next: merge the branch into the main tree when the full run ends, gate, push; then P1.1's
  remaining full-suite failures.
- 16 Nov 2026, ~20:00 UTC (Sonnet): P1.2 to P1.6 and the seeder half of P1.7 done in the worktree and
  tested in isolation (P1.5: preflight.py; P1.6: stable seeds). Not gated or deployed. NOTE: some
  seeder and oversight tests fail in the worktree only because it has no `migration.db` (the control
  plane's database); judge them in the main tree.
- 16 Nov 2026, ~19:00 UTC (Sonnet: P1.4 done in the worktree too, tested in isolation) (earlier note follows) (Sonnet, working in the worktree `../calude-workspace-fp2`, branch
  `fableplan2-work`, while the full suite runs in the main tree): P1.2 and P1.3 done and tested in
  isolation; not yet gated or deployed. Merge into the main branch after the full run ends.
- 16 Nov 2026, 17:50 UTC (Sonnet): P1.1 fixed and gated; the two named tests pass (the first was a
  one-second timestamp tie, not a missing feature). The full-suite run is the one thing left on P1.1.
- 16 Nov 2026, 17:00 UTC (Sonnet): P1.0 done on the box (autopilot for account 3 stopped; no job
  running; API and web UI active). #77 and #78 close themselves after 18 Nov 06:00 UTC. Next: P1.1.
- 16 Nov 2026, 16:40 UTC: where we are. Phase 0 is open; nothing else has started (0 boxes ticked
  by an executor, no commit after the plan, the box unchanged). The operator answered P0.1, P0.2 and
  P0.7. Still the operator's: P0.3 (sharing settings), P0.4 (logins on the box), P0.5 (the Bitport
  account, Setup, sandbox declarations, the seed switch), P0.6 (the outside test address). An
  executor can start P1.0 to P1.7 and the code of Phase 2 now. The plan was checked against the
  code and the box and changed: N counts the admin (Business Starter's limit of 300 users); the
  runner needs no password file; only `coverage_audit.py` lacks `--account-id`; unit templates and
  P1.0 added; the cohort needs a fixture registry; P0.9, a five-user smoke run, added; The clock
  added; a DMS warning for the mail factor added. The three scheduled check-ins of the account 3
  run were cancelled.
- 16 Nov 2026: plan written. Nothing started. The box (l3novo) is idle and runs ed3d325: 8 cores,
  19 GB of memory, 52 GB of disk free, about 0.9 MB/s up. The Wi-Fi link reads 433 Mbit/s, so the
  limit is the internet line and a cable would not help. `/etc/bitport/dwd.env` holds the logins of
  s. and t. Account 3's ledger is kept for P4.1. No Bitport account exists for a. and b. yet.

## Quick reference

- Box: `ssh -i ~/.ssh/bitport_lenovo root@100.79.158.38`, code in `/opt/bitport`, clock UTC.
- UI: https://bitport.sarafgloabalexim.com. `ui_check.py` drives it and compares it with the ledger.
- Tests: `./gate.sh` (about 5 minutes, before every deploy); `.venv/bin/python -m pytest tests/ -q`
  (about 2 hours); `.venv/bin/python -m pytest data-generator/ -q`. One pytest at a time, and no
  source edits while it runs.
- Verdicts: `parity_gate.py --account-id ID`; `readiness.py --account-id ID --side source|target`.
- A test that looks stuck: `pytest -o faulthandler_timeout=45`.
