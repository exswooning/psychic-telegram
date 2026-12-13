## Start here after a context reset

- [docs/OPERATIONS.md](docs/OPERATIONS.md): the boxes and how to reach them, how to deploy to each (l3novo's files
  are not HEAD: patch only the approved commit), dharan's Drive-only Mirror (held deletions: check each on dharan
  first), the campaign's F-family status, Google limits measured here, the watcher script.
- [docs/CODEMAP.md](docs/CODEMAP.md): every module, script, page and unit with what it does, generated from the code
  (`python3 scripts/codemap.py`; `tests/test_codemap_is_current.py` fails when a module is missing).
- [docs/CODE_GUIDE.md](docs/CODE_GUIDE.md): the why. State and history: the State section of
  [docs/tasks/synthetic-10-plan.md](docs/tasks/synthetic-10-plan.md). Ops tools: `scripts/ops/`.

- **Every run makes Bitport better** (operator, 11 Dec 2026, binding): log each issue during the run, classify it
  (bug / Google limit / missing pre-flight / manual step / operator decision), fix + test + campaign scenario,
  deploy, one line in docs/tasks/lessons.md. Before each run read lessons.md and known_issues and run the
  pre-flight checks. Full text: [docs/tasks/lessons.md](docs/tasks/lessons.md).

## Pending Claude implementation task

- [ ] **Next after fableplan2 (21 Nov, operator: "finish fableplan2 before i move dharan.gov.np data"): migrate dharan.gov.np into new.mdharan.com** (23 Nov, operator: the target is new.mdharan.com, not a.; Bitport account 7; Bitport signs in to dharan once, for setup only). Finish the synthetic plan below first, as fast as possible. Mail by Google's DMS (dharan's admin approves Google's migration app); dharan access not sorted yet. Rehearse dharan's exact route on a. → b. (a. protected, Drive by download_upload, Forms rebuilt, split mail + DMS) with `/tmp/p35_dharan.sh N` on the box; then clear a.'s seed data and end the a. → b. campaign before the dharan run. Steps in [dharan-to-a.md](docs/tasks/dharan-to-a.md) apply again.

- [ ] **Queued after fableplan2 (operator, 9 Dec): migrate mail and Drive without admin accounts** (a source bought from a vendor that keeps the admin, or personal accounts). Route chosen: **each user signs in themselves** (per-user OAuth, extending `AUTH_MODE=oauth`, which today moves only the consenting person's own data; `auth._oauth_credentials` refuses other users). Make it as easy as possible for the end user: one link each, one "Allow" click, no app passwords or setup. No Google app verification/CASA for now: build for a per-source-org "Internal" OAuth app (a non-admin user of that org creates the Cloud project, if the vendor allows project creation) and the unverified 100-user cap otherwise: publish that app (In production, unverified: a warning screen, no 7-day expiry; in Testing every grant ends after 7 days -- rclone's docs, docs/tasks/adminless-route.md). IMAP/app passwords and Takeout import were not chosen. Not designed or built yet.

- [ ] Top priority (16 Nov), called **fableplan2** by the operator: [Bitport to 10/10 on synthetic tenants: a. → b.](docs/tasks/synthetic-10-plan.md). The operator no longer has the old tenants' data; a.sarafgloabalexim.com (source) and b.sarafgloabalexim.com (target) are fresh sandboxes. Synthetic data for every benchmark, error and failure, then a seeder that simulates real data for 300 users, then every open code item. Executed by Sonnet, Opus where marked, never Fable. Work it in order; deploy only on an idle box. Never delete account 3's ledger on the box: it holds the only surviving shape statistics of real data. Both tenants are Business Starter (300 users at most, the admin included); the subscriptions end 16 Dec 2026 and tenant work stops 14 Dec. Operator, 16 Nov, for this campaign and for a. and b. only: it may wipe or reset b. and reset seeded data on a. without a typed confirmation each time, cut the box's outgoing network for a few minutes, and reboot the box once mid-run. Every other domain keeps the typed-confirmation rule below.

- Withdrawn (16 Nov, dharan can no longer be read): [dharan.gov.np → a.sarafgloabalexim.com](docs/tasks/dharan-to-a.md). Its safeguards for a government source stay in the code.

- Superseded by the synthetic plan (account 3's tenants s./t. lapsed 16 Nov): [Bitport to 10/10: plan and progress](docs/tasks/parity-10-plan.md). Its meaning of 10/10 and its open code items are carried into the synthetic plan; its history stays.

- [ ] Queued, now Phase 6 of the synthetic plan and only if the link scan binds the mail pass: [Gmail search-first link rewriting → DMS](docs/tasks/claude-gmail-search-first-dms.md). Use server-side search to fetch only candidate email bodies by default; keep exhaustive scans/full 1:1 optional. Not implemented. Respect active-job deployment gates.

## Live-run error rule (operator, 2 Nov 2026)

On account-3 migration runs, and on the a. → b. account's runs, every error STOPS the run, is fixed (opus allowed), then the run restarts from the UI. See monitor/CHARTER.md and the memory note error-stop-fix-restart.

## Job monitor (unattended error feed)

`monitor/watch.py` reads the box's incident feed (`logs/incidents/feed.log`) and spends model tokens only on news: repeats and kinds `known_issues` fixes on its own cost nothing; the rest goes to a cheap model (`MONITOR_TRIAGE_MODEL`, haiku), and only an "escalate" reaches the strong one (`MONITOR_FIX_MODEL`, opus), which works in its own worktree on `monitor/incident-<id>` and never deploys. One lane per running job (`account:job`). Its memory is `monitor/state.json`; its standing orders are `monitor/CHARTER.md`; its results land in `monitor/INBOX.md` for the operator. A SessionStart hook prints `watch.py --brief`, so a context reset keeps the duty. Caps: `MONITOR_MAX_USD_DAY` ($5), `MONITOR_MAX_ESCALATIONS_DAY` (6), `MONITOR_MAX_ATTEMPTS` (2 per fingerprint). Check it first with `python3 monitor/watch.py --dry-run`; run it with `nohup python3 monitor/watch.py &`.

## Newest handoff — 10–11 November 2026 (account 3, to overall parity)

Read [docs/claude-handoff-2026-11-10.md](docs/claude-handoff-2026-11-10.md) first: the errors met (causes, fixes, status),
the box's units, and the autopilot's efficacy. This section is the rules and state that must survive a context reset.

**Operator's definitions and rules (binding):**
- **Parity means overall parity across every service, for every user:** Drive (files, folders, grants, modified times, carried
  settings, Forms with their responses and Sheets), mail (every message, including what the DMS delivered, labels, extras),
  calendar, contacts, tasks. Chat is off by default and not part of parity. A user is not "done" until every service passes.
- **Verify every user**, and when something extra was delivered, find out what it is. Dig into every not-at-parity user;
  do not accept a count without its cause.
- **Mail: split/hybrid by default.** The engine moves only mail carrying a Drive link (rewritten, before the DMS); the DMS moves
  the rest. Never move bulk mail by the engine. Any run that moved mail another way must be reported.
- **Drive: server-side copy.** Binary files must not fall back to download-and-upload; Apps Script projects are the only
  expected download-and-upload files.
- **DMS:** started from the command line for full scope (the web UI limits a fresh import to 5 users). Re-run as a delta until
  failures are zero (`dms_delta_loop.py`). Verify each user as its mail lands (`dms_user_verify.py`).
- **Repairs:** ON for verify-and-repair (the operator now wants repair per user, in parallel, after each user's verify). An
  operator's pause holds against automatic follow-ons. Tally follow-ons never re-move mail automatically.
- **Never notify external people** about changed links or moved files. An internal notice is an option, off by default.
- **Approval and teardown** of a migration are an operator's click or word only, never a timer. Teardown of the sandbox: show a
  dry run first, then clean staging shared drives, the Cloud project and the DWD grant, and verify the old key fails.
- **Deletes and wipes** are sandbox-only and need the typed confirmation. Before deleting, look at the target.
- **Token budget is limited:** react to the autopilot's REPORT.md and INBOX, do not poll, keep reports short.
- **Passwords:** do not store or echo credentials in the repo, memory or logs. The box holds its own (`/etc/bitport/dwd.env`,
  root-only). The operator shared the source admin password in chat on 10 Nov; recommend rotating it.

**Box and tools:**
- Box `l3novo@100.79.158.38`, clock UTC (operator is Nepal, +5:45). Root by the operator's SSH password (held by the operator);
  read-only access via `monitor/box.sh`. Deploy = hash-checked copy to `/tmp/py11`, copy in, `py_compile`, restart only what loads
  the file, and never while a run is live (a `bitport-api` restart can kill an API-started run).
- Units: `bitport-parity` (`parity_loop.py`, checks each user as its pass finishes), `bitport-autopilot` (`autopilot.py`: playbook,
  REPORT.md, INBOX.md), `bitport-dms-fresh` / `bitport-dms-delta-loop` / `bitport-dms-user-verify`, `bitport-post-dms`,
  Ollama (snap, capped 7 GB / 2 cores; model `qwen2.5-coder:7b`, summaries only, never actions).
- Checks: `fidelity_audit.py` (every file's grants, modified time, settings), `form_deep_check.py` (Forms, responses, Sheets;
  `known_differences.json` lists operator-accepted differences), `mail_dead_links.py` (full mail read: link emails, search miss
  rate, dead links), `dms_link_rewrite.py`, `sharing_report.py` + Sharing panel, `tally.py` (per-service counts).
- Known limits: Gmail search misses ~79% of link emails (use the full read); the Forms API cannot copy an image it cannot fetch;
  the box is on Wi-Fi (a wired port `enp1s0` has no link yet); the DMS console reports only totals, so per-user landing is inferred.

**State at the end of 11 Nov (UTC):**
- Account 3 (s.sarafgloabalexim.com -> t.sarafgloabalexim.com, 45 users) was wiped and remigrated in split mode. Drive is complete:
  38,513 files and 2,388 folders. The DMS fresh import (45 users) is running; its delta loop waits for it to finish.
- Verified so far: audit@ and buildingpermit@ identical (mail). Not at parity: admin@ (10 extra messages on the target), it.department@
  (9 DNS-failed emails), ward10@ and ward11@ (one missing), suchanaadhikari@ (a CATEGORY_PERSONAL label), administration@ and info@
  (still importing). Mailbox counts for many users read about 100%, but are not yet verified.
- Parity table caveat: its "gmail count" check counts only what the engine wrote, so it reads 0 for mailboxes that have their mail.
  Do not trust that line; use mailbox counts and verify results until the check is fixed.
- Open: the suchanaadhikari Form image (accepted as a known difference); the wired cable; the source admin password rotation.

## Latest operator handoff — 30 October 2026

Read [docs/claude-handoff-2026-10-30.md](docs/claude-handoff-2026-10-30.md) before migration work. It supersedes older defaults below: full mail runs now prefer complete link scan + DMS, routine mail completion uses counts (not 1:1), and full verification remains optional. The operator explicitly resumed the sandbox run on 30 October 2026; see the current-state note in the handoff.

# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Google Workspace tenant-to-tenant migration engine (Drive, Gmail, Calendar,
Chat, Contacts, Tasks) that grew a SaaS control plane on top of it. Three
layers, in the order they were built:

1. **The migration engine** (`main.py`, `*_engine.py`, `resilience.py`,
   `config.py`, `db.py`, `auth.py`) — a CLI tool, documented in full in
   `README.md`. Read that file for auth modes, transfer modes, the scope
   manifest, and the runbook; it is accurate and not repeated here.
2. **`webui.py`** — an embedded single-operator dashboard and job runner
   (port 8080) that predates accounts. Still real and load-bearing: it owns
   the one-job-at-a-time `Job` class, the seeder/reset/wipe launchers, and a
   large `/api/*` surface the SPA calls.
3. **`api_server.py`** (FastAPI, port 8090) + **`migration-webui/`** (React
   SPA at `/app`) — the multi-tenant SaaS layer: accounts, sessions, the
   Setup/Seed Wizards, WebSocket-pushed job state. This is where almost all
   product work happens now.

Both backends serve the same origin in production, split by path (see
`Caddyfile`): `/api/v2/*` and `/ws` → api_server.py (8090), everything else
→ webui.py (8080), which also serves the built SPA under `/app`.

## Commands

**Python** (from repo root, `.venv` already created):
```bash
.venv/bin/python -m pytest tests/ -q          # full suite (200+ files; several minutes)
.venv/bin/python -m pytest tests/test_foo.py -q                    # one file
.venv/bin/python -m pytest tests/test_foo.py::TestClass::test_x -q # one test
.venv/bin/python -m pytest data-generator/ -q  # the seeder's own tests (separate conftest.py)
```
No linter is configured for the Python side. The suite needs `requirements-control-plane.txt`
installed too (`httpx` for Starlette's TestClient): without it 17 API modules `importorskip`
and the run still reads green -- check the skip count, not just the failures.

**Frontend** (from `migration-webui/`):
```bash
npm run dev            # vite, local dev server
npm run build           # tsc --noEmit && vite build -- catches type errors the tests won't
npx vitest run          # full suite
npx vitest run src/pages/Foo.test.tsx   # one file
npm run lint            # eslint, zero-warnings
```
Always run `npx tsc --noEmit` (or the full `build`) after a frontend change,
not just vitest — vitest's transform is more lenient than the real compiler,
and a type error in a test file only surfaces here.

**Building for deploy**: `VITE_CP_BASE="" npm run build` — the empty base is
required, or the bundle bakes in `http://localhost:8090` and every API call
breaks in production. `cat dist/assets/*.js | grep -c localhost:8090` should print
exactly 1 (an inert placeholder string in Settings.tsx), never more. Each page is its own
chunk (`React.lazy` in `App.tsx`), so a per-file `grep -c` prints one count per file.

**Deploying**: `./sync_vps.sh user@host /remote/dir [keyfile]` — first dry-runs
by *content* to see what would change on the box. **If nothing that runs changed
(the frontend, tests, docs) it restarts nothing and touches no job** — a colour
change must never cost a twelve-hour seed. Any other file restarts the units and
the output names the files that forced it; `FORCE_RESTART=1` restarts regardless.
It then rsyncs the tree (excluding `.venv`, `keys/`, `migration.db`, `logs/`,
`node_modules/`, other live state), installs
`requirements.txt`/`requirements-control-plane.txt` idempotently, syntax-checks
under the target's Python, warns (but does not block) on a dirty tree or an
in-progress `full_setup.py`/`seed_sandbox.py` run that the restart is about to
kill, then restarts the systemd units -- refusing outright over a running job, except a
lone mirror cycle, which it waits out (`MIRROR_WAIT_SEC`, 240). `install.sh` is the from-scratch
installer for a box that has never run this before (creates the venv, the
first superadmin account, systemd units, Caddy config, and -- asked, default yes --
key-only SSH plus fail2ban through `harden_ssh.sh`, which leaves passwords on while
root has no key).

## Architecture notes that span multiple files

**Two Python versions matter.** Dev happens on macOS with a newer Python
(3.14 at last check); the VPS runs **3.12** since 2026-10-10 -- deadsnakes' python3.12
beside Ubuntu 22.04's own 3.10, switched by `switch_python.sh` (measured on the box: the
engine's own work 11% faster, a plain Python loop 36%); the 3.10 venv is kept as
`.venv310` and `switch_python.sh rollback` puts it back. Syntax newer than 3.12 parses
locally and fails on deploy. `sync_vps.sh` syntax-checks under the box's own venv
interpreter for exactly this reason — trust that check over local `python -m py_compile`.
A fresh `install.sh` on 22.04 builds 3.10 unless python3.12 is installed first.

**Per-tenant isolation is by directory, not by column.** A SaaS account's
tenant config lives in `keys/{account_id}/{source,target}-sa.json` and
`data/accounts/{account_id}/migration.db` — not as an `account_id` column on
the engine's own tables. This is why the engine modules
(`drive_engine.py`, `gmail_engine.py`, `db.py`, ...) never needed to change
for the SaaS pivot: each account gets its own complete, isolated copy of the
same single-tenant world. `accounts_auth.py` owns this mapping
(`tenant_configs` table, one row per `(account_id, side)`).

**Domain-wide delegation is granted per service-account client ID, not per
account or per domain.** Copying a key file carries its live delegation with
it. `full_setup.py` orchestrates provisioning a Cloud project + service
account + DWD grant end to end (driving a real browser via Playwright for the
Admin Console steps — see `dwd_helper.py`, `gcloud_browser_auth.py`); DWD
propagation after a grant is accepted can take up to ~15 minutes, and
`verify_scopes.py` is the only way to check it (Google exposes no read API for
a delegation entry — it's confirmed by successfully minting a token per
scope).

**Seed and migrate each have their own key on the source, each delegated exactly
its own scope set** (`separate_credentials.py`). Delegation is one list per
service-account client ID, so one shared key meant the migration's source
credential could write, and "narrow for migrate" was an overwrite the next seed
undid. Now: the account's `source-sa.json` is delegated exactly
`verify_scopes.migrate_source_scopes()` -- what a migration requests, every pass on
and both offered transfer modes (`drive`, for a server-side copy, is its only write
scope; SSO reads SAML profiles with `inboundsso.readonly`, and the app-grant list
behind `admin.directory.user.security` is a report, not a migration step) -- and that is
also what `required_scopes(source)` (the run's gate) and `grant_scopes(source)` (every
grant path) return. `seed-sa.json` (same Cloud project, found by project id, so
accounts sharing a source tenant share it) holds `separate_credentials.seed_scopes()`.
The seeder always uses it (`seed_sandbox._use_own_key`) and on a tenant without one
creates it first (gcloud signed in as the source admin through `gcloud_browser_auth`,
then both entries written by `dwd_helper --no-merge`, then probed until propagated).
A migrate launch narrows the source entry back to exact if a seed write scope ever
mints on it again (`main._gate_on_delegation` -> `narrow_if_wide`). The target is
unchanged: it is written to in every mode.

**`domain_guard.py` protects every domain a setup wizard has ever configured,
automatically, from the seeder and reset/wipe tooling** — protection starts
the moment a `tenant_configs` row is written, not from an opt-in list. A
domain must be explicitly declared a sandbox (`domain_guard.py --revoke`, or
the `DomainSandboxToggle` UI component) before it can be seeded or reset. This
guards two different operations (seeding writes fabricated data; reset/wipe
deletes real data) and `refuse_reason()` takes an `action` argument so the
message names the right one.

**A domain ever configured as a source stays protected, from every account,
permanently** (migration 013: `source_domain_protections`, append-only by trigger;
`domain_guard.source_refuse_reason` / `require_not_source`, which every target-write
path and writable source client calls). The one way out is an operator declaring it a
sandbox (a revocation, on the record) -- never for a government domain (`is_government`),
which nothing can declare. The operator's rule, 2026-10-23: real sources stay protected,
declared sandboxes can be seeded and reset again. The Wipe/Delete/Remove buttons ask the
server (`/api/v2/domain-guard/{domain}` `immutable`) instead of disabling a whole side.
The suite declares its own `SOURCE_DOMAIN` a sandbox (conftest); a test about source
protection itself takes the `real_source_guard` fixture.

**A subprocess launched by `webui.py` or `api_server.py` does not reliably
survive a restart of its parent's systemd unit**, even with
`KillMode=process` set (which only protects the unit's *own* main PID, not
children) — `full_setup.py`'s runs use `start_new_session=True` and mostly
survive; `webui.py`'s `Job` launcher (seed/reset) does not use it at all and
is fully exposed. `sync_vps.sh` checks for either process before restarting
and warns if one is running — **do not deploy while a real migration, setup,
or seed job is in flight** without heeding that warning.

**Stop is cooperative, and only looks between items.** SIGINT sets a flag the
Drive walk reads between files, so one file with a hundred slow grants keeps a
"stopped" run alive for an hour. The Jobs page's second press on the same run
sends SIGKILL (`POST /api/v2/jobs/{pid}/stop` with `force`, audited as
`job.force-stop`, refused for any pid `webui._external_processes()` does not
list). Work already in the ledger survives; a file mid-copy does not.

**The dead man switch (`deadman.py`) is a real, destructive automation**,
armed on the production VPS. `require_checkin` mode means *only* a current
TOTP code from the dedicated check-in account resets its countdown — logins,
deploys, and SSH sessions do not count, by design. `totp.py`'s seeds live at
`/etc/bitport/totp.env` (root-only); once an authenticator is enrolled for
the check-in account, the API refuses to issue another one (see
`_refuse_new_authenticator` in `api_server.py`) — recovery from a lost device
is by root editing that file directly, not through the app.

**A run is watched, judged and reported without anyone asking.**
`run_watch.py` (started by `api_server.py`) *observes* `job_admission` — every
job, whether webui.py or api_server.py launched it, registers there, so nothing
in webui.py had to change. It records start/finish in `run_events`, builds a
report when a `migrate`/`delta`/`seed` job ends (`run_report.py` → JSON + a
human PDF + a Claude PDF under `logs/reports/<account>/`), and opens an
**incident** (deduped by fingerprint over 6 h) for: a crash (a signal death is a
*negative* rc — judge `!= 0`, never `> 0`), a clean exit that failed its
benchmarks, a burst of new failures, or a stall. Each incident has a brief in
`logs/incidents/<id>.md` (also `GET /api/v2/incidents/<id>/brief`, the
"Copy brief" button, and `incidents.py show <id>`), plus an append-only
`logs/incidents/feed.log` — tail it, or run a `Monitor` on it, to be told the
moment one opens. `run_watch.list_runs` reads that same `run_events` table back
out as a full history (paired started/finished by `(job_name, pid)`, newest
first) for the **History** page (`GET /api/v2/history`) — every run of every
kind this account has ever had, not a recent window. `repair` is the one job
kind absent from `run_events`: `_start_repair` runs as a plain background
thread rather than an admitted subprocess, so it never registers with
`job_admission` and keeps its own small `repair_runs` table in the account's
own ledger instead — merged in by the same History endpoint rather than
changing how repair is launched.
Benchmarks (`benchmarks.py`) have four outcomes; **a check nobody could make is
`unknown`, and a report with any required `unknown` is `UNVERIFIED`, never
`PASS`.** The ledger alone cannot say the tenants agree, so fidelity
benchmarks read from `run_fidelity`, written only by `main.py tally`
(`tally.py`: counts both tenants, spot-checks a sample of DONE users for
checksums/timestamps/sharing). A tally older than the run it is used for is
ignored. Throughput is items written *during the run*, never the ledger total, and per worker
it divides by the user workers the run could keep busy (`busyWorkers`: the pool, or
the users it wrote, whichever is smaller) -- never the whole pool.

**The A/B benchmark (`ab_transfer.py`, Benchmarks page) ranks arms by errors, then speed.** Arms run
side by side by default, each on its own copy of the ledger (`BITPORT_LEDGER`, `ledger_copy`) and
scratch, then the arm(s) with the fewest errors are re-timed alone -- side-by-side times share one
box and one Google quota, so they rank errors, not speed. `--sequential` is the old way;
download_upload + engine is skipped (`--include-slow`); Chat is left out (`ALL_SERVICES`,
`VERIFY_SERVICES`). `arm_errors` scores failed items + every counted difference, and an arm whose own
1:1 check did not run (UNVERIFIED) or whose mail import was skipped is never ranked. The winner is
the default for a new run that names no transfer/mail mode (`api_server.ab_default`). Each arm
clears its user's `user_verification` first: `verify_sample --services all` was once dropped as an
unknown name, so every arm read stray rows from other verify jobs.

**What a 1:1 check downloads, and what it does not (measured 2026-10-31, esc.mrc: 84 -> 23 min,
same verdicts).** Gmail: a message the engine compared byte for byte as it wrote it
(`migration_item_receipts`, written when `MAIL_COMPLETION_CHECK=full` or for split link mail) is
checked by labels, read state, date and Message-ID only -- Gmail cannot change a message's content
after it is written (`Verifier._receipts`, `VERIFY_USE_RECEIPTS=0` reads every body). Drive: equal
`md5Checksum` and size on both tenants are taken as identical without downloading either file
(`VERIFY_TRUST_MD5=0` restores the download). A Form is compared by its body through the Forms API
(`native_fidelity.compare_form`), never by Drive comments, which answer 404 for a Form. Repair's
retained `.Repair backup -` copies are Bitport's own, not strays. Benchmark arms skip migrate's
own acceptance check (their 1:1 check is the judge) and register as `ab-migrate`, so they are
never judged or reported as a migration. `auth.source_drive(writable=True)` returns the real client
past the protected-source guard (a98ead0 had returned the read-only wrapper, so no deliberate source
writer worked). `move_probe.py` tries a one-byte move by each route; Move is offered only after a
direct pass, and a protected source is never written to.

**What no single run watches is watched by `oversight.py`** (the API's `_oversight_loop`, every
`OVERSIGHT_SEC`=600, 0 = off; `python oversight.py` sweeps once). Nine checks, each a normal incident
of kind `watch_*` that closes only when the same check runs again and no longer finds it: repairs that
never converge (a trigger and its handler disagreeing), a file far past its budget or a user with no
progress, a one-to-one verdict that moved with nothing run in between, failures `known_issues` cannot
name, `SOURCE_CHANGED` rows, a box with no idle gap for hours (no deploy can land), a tenant that is
no longer ready (readiness, at most hourly, recently active accounts only), an open Google Workspace
incident, and one account's ledger or logs naming another account's domain. Deploy drift (box files
against HEAD, the UI build against the last UI commit) needs git, so it is `monitor/watch.py --drift`
on the operator's side, hourly in its loop, written to `monitor/INBOX.md` only when it changes.

**A deploy can wait for the repair backlog, so the backlog yields to one** (`verification_repairs.deploy_pending`,
the file `logs/deploy_pending`). A deploy script that has to wait for an idle box touches it each loop and
removes it when done; while it is fresh (under six hours) the dispatcher starts no batch, and a backlog job
(`VERIFY_YIELD_TO_DEPLOY=1`, set only by the dispatcher) takes no new user -- those it already has finish. A
batch holds `VERIFY_BACKLOG_USERS` (12) users for `VERIFY_MAX_WORKERS` (4) workers, so a freed worker takes the
next user. Before this, batches of four ran until the slowest finished and the next started within a minute: no
60-second gap for hours (`watch_box_busy`). `sync_vps.sh` does not touch the flag yet.

**Handling an incident.** Read the brief; reproduce from its evidence; fix on
a **test sandbox tenant**, never a real one; add a test. **Do not deploy
unattended**: `sync_vps.sh` restarts services and a webui-launched seed or a
migration dies with it. Say what you changed and let the operator pick the
moment (an API-only change needs only `systemctl restart bitport-api`, which
does not touch a webui-launched job). Then `incidents.py resolve <id> -m
"<what fixed it>"` -- or let it close itself: the watcher's `sweep_cleared` (once a
minute) closes an incident when its own condition clears, with the reason in its note
and a `RESOLVED` feed line -- a crash, stall or traceback by a later run of the same job
exiting 0, a failed benchmark by a later passing report, a failure burst once none of it
is left in the ledger, held deletions once none waits, mirror lag once caught up or
switched off, the DMS once started, a teardown once done or un-approved, a failed
benchmark once a later report passes that same check. Only evidence closes one, never
time. A run killed after a Stop that names its pid in `operator_actions_log` is
recorded STOPPED, not crashed (`run_watch.stopped_by`) -- both Stop endpoints always
audit, with a default reason when none is given. Notifications are opt-in via `INCIDENT_NTFY_TOPIC`,
`INCIDENT_WEBHOOK_URL`, or `INCIDENT_GITHUB_REPO` + `INCIDENT_GITHUB_TOKEN`
(the last opens an issue a Claude Code routine can be pointed at); none is set
by default and a failed send never fails a run.

**Who moves the mail is a per-run choice (`mail_mode`), and full mail runs default to
`split` (30 October operator change; see latest handoff).** `engine` explicitly moves
all mail; bounded samples and non-mail runs still use it. A full run with no mode
uses a complete link scan followed by the DMS hybrid. Count completion is not proof
of rewritten-content, label or overlap fidelity. `dms`:
Google's Data Migration Service does, and the run migrates everything else.
`split`: the engine inserts only mail that carries a Drive link and rewrites it;
the rest is written `SKIPPED_NO_DRIVE_LINK` (`config.DEFERRED_TO_DMS`) and moved by
the DMS **after** the run — before, and the DMS moves link mail unrewritten and the
engine then adopts that copy. **Ordered passes are the rule for every mode, not only split**: `_mail_plan` orders any run that is rewriting links and has Drive plus mail or calendar (a calendar description carries Drive links too); with rewriting off ordering would only cost the interleaving. Two invariants make split safe, both decided in
`api_server._mail_plan`: the run is `--ordered` (every target account the run needs
created first -- `main._ensure_run_accounts` -- then Drive for *every* user, then mail,
then calendar, contacts, tasks and chat; `main.ORDERED_PASSES` — a link names whoever owned the file, and an interleaved run reads
mail before other users' Drive has migrated, leaving those links on the source
tenant forever), and rewriting is forced on. **Deferred mail is owed, not
declined**: `tally`, the report and the migrations page count it apart from
`SKIPPED%` decisions, or a split run that never reached the DMS would score mail
parity 100%. Status is per user, not per service, so an ordered run prints `PASS
i/n pid=…` markers and the detail page says which pass the "users done" counts
belong to. **The DMS starts on its own** (`StartMigration.dms_after`, default on):
after a *clean whole-tenant split run* it is launched as a job named `dms` by
`api_server._follow_on` (the follow-on rides `_start_admitted`'s waiter, and the
queue payload, so a job that waited for a slot still does it), beside a `dms` run
straight away. It only asks the source admin to approve a connection and waits
(`dms_migrate.py --apply --watch`); nothing moves until they do. It does **not**
start over a failed, running or blocked user — their link mail would cross the DMS
unrewritten — and says why as a `dms_not_started` incident. Never for a sample, a
dry run, or a chosen few users. Its identities come from the account's own ledger
(`_export_identities_csv`), not the repo-root `identities.csv` the seeder leaves.

**A split mail pass replaces a DMS copy that still carries the source links** (`gmail_engine._replace_dms_copy`, via
`dms_link_rewrite.replace_copy`; 7 Dec 2026). When the DMS delivered link mail before the run (the order a. -> b. used),
the live copy with the email's Message-ID IS the source email, links and all: the pass inserts the rewritten one into
its conversation, reads it back, and only then deletes the DMS copy. Any other live copy (a user's edit, another
message) is still refused (`gmail.reset_leftover`); a read-back that differs keeps both (`gmail.dms_copy_unrewritten`).
Before this, the final run refused 9,234 such copies, 280 users read FAILED, and they were rewritten over SSH. The full
verify after the DMS waits while any FAILED_SPLIT message is left (`_start_verify_after_dms`).

**Repair also rides along on its own, on any real (non-dry) run** — `then` on
`_run_admitted`/`_start_admitted` is a list of follow-on kinds now, not one, run in
order (`_wait_then_release` iterates it; one failing does not block the next): a
whole-tenant split run gets `["repair", "dms"]`, everything else that is not a dry
run gets `["repair"]`. `repair.run_all`'s own docstring already promised this
("Called automatically at the end of a migration") and the manual endpoint's
refusal already claimed it too ("repair runs automatically when it finishes") —
neither was actually wired up before `api_server._start_repair`/`_follow_on`. The
manual `/api/v2/repair/{id}` now calls the same function (so the two can never
drift) and keeps its own guard (refuses while a migration is running); the
automatic path has none of its own, because `_follow_on` only ever runs the
instant after this account's job_admission slot has been released.

**An ordered run also repairs itself between the Drive pass and whatever comes
next** (`main._repair_between_passes`, called from the pass loop when a pass just
run was `drive` and another pass follows) — the gap `_auto_repair`/the API's
automatic follow-on cannot close, because both only run once, after the WHOLE
run exits. Without this, a file that permanently failed to copy left its Drive
links pointed at the source tenant forever once mail started rewriting them
(`link_rewrite.py` leaves an id it cannot map exactly as it found it — safe,
never corrupted, but wrong once the source is later decommissioned). Deliberately
narrower than `repair.run_all`: only `repair.retry_drive_stragglers` (a plain
Drive re-run for the affected users — `drive_engine`'s own `get_target_id` check
means a fresh walk skips everything already mapped and retries only what is
still missing, no bespoke per-item re-fetch needed, unlike Gmail/Calendar's
stranded items) and the ACL quota reconcile-then-reapply cycle, because neither
writes `identity_map.status` — safe to call mid-run only because this always runs
at a pass boundary, after `run_batch`'s own worker pool has fully drained. The
false-done/stale-user/stale-grantee families in `run_all` are end-of-run
housekeeping about a run's FINAL state and stay there. `retry_drive_stragglers`
is also wired into `run_all` itself now, as a new `drive_stragglers` family —
previously a generic copy failure (a stray 500, a 404) matched nothing in
`RETRYABLE_FAMILIES` and stayed permanently failed even after the automatic
end-of-run repair.

**The rate limiter now learns from the first quota rejection, not only the
last** (`resilience.retry_on_google_error`'s new `on_quota_rejection` hook, wired
to `drive_engine._retry`'s `project.penalise`): a single call's own retry ladder
used to run up to ~4 minutes deaf to its own rejections, so a burst of concurrent
grants each ground through their own ladder in ignorance of the others before the
`AdaptiveRateLimiter` ever heard about it — live, 425 ACL grants permanently
failed during one such burst while the limiter's own "no pushback" reading (still
mid-ladder, nothing had reached exhaustion) read as nothing being wrong. The hook
fires on every attempt Google rejects for pacing, immediately, so concurrent
siblings under the same project limiter see the reduced rate within seconds.

**The rate limiter's ceiling is discovered once and then permanent, not a number it
keeps probing past.** The constructor's `ceiling` (`DRIVE_PROJECT_QPS_CEILING`, 1200)
is a guess made before anything about a project's real limit is known, deliberately set
high so it is never the binding constraint — confirmed live, a run can sit flat against
it for hours, zero rejections, using a fraction of even that. `AdaptiveRateLimiter.
penalise()` now tightens `self.ceiling` itself, permanently, to 95% of the rate that just
broke, the first time Google actually says no — not only the pre-existing `_ceiling_hint`
(same 95% margin), which only ever softened the climb *back up* to a rejection point and
forgot itself after two clean probes, letting the rate walk straight past the real limit
toward the old guessed one again. Ratchets down only: a second, lower rejection tightens
it further; nothing ever loosens it back up, because a clean stretch is not evidence the
true limit rose. One structural consequence: once the tightened ceiling converges with the
hint's own cap, `acquire()`'s own guard (`rate < ceiling`) stops calling into the
hint-forgetting logic at all, so `_ceiling_hint` can end up permanently set rather than
returning to `None` — harmless (nothing downstream reads it as though a fresh probe were
still due), but worth knowing if `stats()["ceilingHint"]` on the Metrics page never clears
after a real rejection.

**A real crossing is one event, not one per concurrent worker that happened to be mid-flight
when it landed.** Measured live: 11 different workers each called `penalise()` within 1.3s of
each other, all blaming the SAME ceiling crossing — each one multiplying an already-just-cut
rate by 0.7 again, so the multiplicative decrease meant for ONE correction compounded eleven
times (`0.7**11 ≈ 2%`; 278 calls/s to 5.0), and the climb back afterward starts from a rate far
lower than the one real correction ever justified. `penalise()`'s new `debounce_window`
(default 2.0s) coalesces this: `_rejections` still counts every call Google actually refused
(honest reporting of how often it happened), but the rate/ceiling change applies only to the
first call inside the window — everything closer than that to the last real change is the
same crossing arriving late, not a fresh one.

**A discovered ceiling survives the process that found it.** Every one of the fixes above
still starts a *fresh* process back at the guessed 1,200 — confirmed live, restarting the
same migration five times in one day made every single one re-crash into roughly the same
~78–280/s range from scratch, each rediscovery costing real failed items on the way down.
`drive_engine._project_limiter(qps, tenant, db=...)` now reads the account's own ledger
(`MigrationDB.load_rate_ceiling`) for a previously-proven ceiling on this exact tenant side
and starts there instead — `min()` against the configured safety guess, never *above* it, so
a stale or bogus learned value can't start a run more aggressively than the deliberately
conservative default would. Every real `penalise()` backoff writes the new ceiling back
(`save_rate_ceiling`, one row per `tenant` in `rate_limiter_ceiling`, newest wins) so the
*next* run on this tenant starts warm. Both directions are advisory only — a read or write
that fails logs a warning and falls back to the old guess-and-discover behavior; it must
never be able to stop a migration starting or running.

**The production default for how Drive content moves is `server_side`, not `download_upload`**
— `config.py`'s own default since 2026-10-18 (and `TRANSFER_MODE=server_side` in
`systemd/bitport-api.service`); tests pin `download_upload`, the path they were written for.
A customer source (protected, not a sandbox) keeps it: its one write scope, `drive`, is held
by `auth.ReadOnlyDrive` to files.copy into the run's own staging drive; move and link_flip
are refused on it, and no seed key is made. **A government domain (`*.gov`, `*.gov.np`, ...)
is always protected** (`domain_guard.is_government`): it can never be declared a sandbox.
`download_upload` streams every file's bytes through the box running `api_server.py`;
confirmed live, that host's own CPU/network was the actual bottleneck, not Google's quota
— the rate limiter sat at its own configured ceiling (1,200 calls/sec, near-zero pushback)
while only ~34.5 calls/sec were ever achieved. `server_side` asks Drive to copy the file
itself (`files.copy`), so no bytes cross this host at all — but it needs a per-user staging
shared drive on the target (`drive_engine._ensure_staging_drive`) that grants the
**source**-domain user organizer access to it, which depends on the target tenant's own
external-sharing settings actually allowing that cross-domain grant. `StartMigration.
transfer_mode` (`Literal["download_upload", "server_side"]`, `link_flip` deliberately never
offered here — deprecated, benchmark-only, briefly makes the source file public) overrides
this per launch, passed as an env var to just that subprocess; the Start Migration dialog's
"How does Drive content move?" section defaults to leaving it unset (this server's own
config) rather than assuming every target tenant's sharing settings allow the staging-drive
grant.

**A government source is read-only by Google's refusal; "exact copies" is the operator's
switch out of that, and it can write to the source without Bitport asking.** Google's own
Drive audit log on dharan.gov.np (2026-10-19, read with `admin.reports.audit.readonly`, now on
every protected source's grant): a cross-organisation server-side copy of a **Form**, or of a
**Sheet that collects a Form's responses**, makes Google also copy the Form into the source
owner's My Drive as "Copy of <form>" (event `copy`, `copy_type: internal`, actor = the user,
no app); an **Apps Script** copy lands there too ("Copy of", then renamed). 12 such copies,
no original touched. So on a protected source (`DriveMigrator._strategies_for`) only Docs,
Sheets not linked to a Form (`_form_sheets`; unknown = not safe), Slides, Drawings and
non-Google files take a server-side copy; a Form is REBUILT instead (`native_api.copy_form`:
forms.get on the source, forms.create + batchUpdate on the target -- items, sections, quiz,
images, video, and branching set in a second step with the target's own section ids, since
Google takes a jump on every option of a question or on none; not carried: past responses,
the responses-Sheet link, file-upload questions; `migrate_forms`, `forms.body` on the
target, forms.googleapis.com in `ensure_apis`; tested 15/15 identical on s.->t., source
untouched); a type every route declines stays `SKIPPED_UNEXPORTABLE`; and each user's Drive pass lists their source files before and after
(`_source_tripwire`, by id -- a copy keeps its original's createdTime) and records anything
added or gone as `SOURCE_CHANGED`.

**A share with a colleague who has no target account yet is owed, not lost**
(`config.OWED_GRANT`). A run for a few users shares their files with colleagues not
migrated yet. The engine asks the target directory once per colleague
(`drive_engine._target_account_exists`); a 404 records the grant as
`OWED_GRANTEE_NO_ACCOUNT` at once, never through the retry ladder. Drive's own "no
Google account" 400 gets two tries (`resilience.NO_ACCOUNT_RETRY_BUDGET`), then is
owed too. `repair.reapply_owed_grants` (start of `run_all`, so every run's automatic
repair, and hourly on every idle account -- `api_server._owed_grants_loop`, for an
account an admin or a mirror cycle created) grants each owed share whose colleague now
has an account, through the engine's `reapply_acls` (which also puts back the
modifiedTime a grant moves). The status does not start with `SKIPPED`, so the
one-to-one check counts it missing until then; `GET /api/v2/owed-grants` feeds the
header's notifications. An outsider with no Google account stays
`SKIPPED_GRANTEE_NOT_ON_GOOGLE`.

**The source is indexed when a pair is ready** (`api_server._start_discovery`, a `discover` job: `main.py discover --include-mail`, the ETA baseline): after `link-domains`, and after an identity-map build ends cleanly (`_discover_when_mapped`) -- but only when the account's ledger maps THIS pair's users. A ledger outlives the pair it was built for, so a scan over whatever is mapped could read the previous pair's tenant; it says why it did not start instead.

**`reset_target` also trashes Google's own welcome mail** (`from:mail-noreply@google.com`, `trash_google_welcome_mail`): the seeder's reset only trashes `@seed.test` mail, the source mailboxes hold the same two welcome messages and a migration copies them, so each reset-and-rerun cycle used to stack another pair on the target. The listing excludes the trash, so its count is also the check.

**One-to-one findings are repaired on their own, and every fix is recorded per kind.**
`known_issues.py` lists each kind of finding seen live (dharan, 2026-10-23) with its
cause, its fix, and whether that fix is automatic; `verification_repairs.enqueue_findings`
tags every finding in `verification_repair_queue.issue`, and when a fresh, complete
(never sampled) check no longer finds it the row turns RESOLVED and one line goes to
`issue_fix_log` (who, which kind, how it is fixed). The One-to-one page shows it ("Known
issues and how they are fixed", `GET /api/v2/known-issues`). The automatic part is the
account's repair policy (`verification_repairs.enable`, switched on by any UI One-to-one
run or a full migration): `api_server._dispatch_verification_repairs` re-verifies, once a
minute when the account is idle, up to 4 users with open findings, and
`scoped_repair` runs every handler that applies -- target writes only, each user once per
unchanged fingerprint. Add a kind to `known_issues.ISSUES` when a new one is understood,
with a handler if one can be automatic. What the live kinds taught:
- **Gmail filed migrated SENT mail as received** (INBOX, or CATEGORY_PERSONAL): the From
  is the old domain's address, not the new account's. Labels are realigned after every
  insert (`migration_checks.verify_written_mail`, `MIGRATION_CHECKS`, on) and by repair.
- **One source file shared with many users is copied once per user** when its owner is
  not in the migration (dharan: 112 files, 552 copies, one with 22). Every copy is a right
  answer for a link or a shortcut: `db.targets_for_source_id`, `verify_sample.copy_lookup`.
  A shortcut resolves to any user's copy (`_fixup_shortcuts`); one skipped before that
  copy existed is re-walked once something new has been copied
  (`repair.unresolved_shortcut_users`).
- **A read-only source grant cannot call `spreadsheets.getByDataFilter`** (Google wants
  the full Sheets scope): cells are read with `spreadsheets.get` + A1 ranges
  (`native_repair.read_sheet`). Embedded Doc/Slide images are compared by the hash of
  their bytes, fetched from their signed URLs (`native_fidelity._hash_images`).
- **A file edited on the source after it was copied keeps its stale time**:
  `repair.fix_modified_times` leaves it (`editedOnSource`) for the delta.
- **Google accepts a task with an empty title** (measured on the sandbox target): the
  engine keeps it empty; `finding_repairs.repair_tasks` puts back old "(untitled)" ones.
- **Directory profiles are reported, never a block**: `run_batch` still migrates a user
  whose profile could not be synced (the operator's rule, 2026-10-23).
- **A Message-ID can sit far down a long header block** (dharan: bytes 8,818 and 11,426):
  `gmail_engine._message_id_header` reads to the blank line that ends the headers, never a
  fixed window -- an 8 KB one read them as missing, and a body line as a header.
- **Profile and group dependencies are findings, not gates**: `migration_acceptance.
  dependency_preflight` returns them (`result["dependencyFindings"]`); as a gate it refused
  every Drive re-walk on dharan, so the six flagged files were never copied.
- **A chat message from a bot or an unmapped sender is re-posted by the user as
  "[originally from users/…] text"** (Chat lets nobody post as them): the check names it
  (`chat.attributed`), a difference with a reason, never an identical.
- **`/api/v2/domain-guard/status`: `immutable` means nothing can lift it** (government,
  `PROTECTED_DOMAINS`); `sourceRefused` means a source not yet declared a sandbox. Reading
  every source as immutable disabled the very toggle that declares one.
- The Verification page's pair card ("<source> → <target>", from the account's own
  domains) opens "Where the differences come from": per-service and per-kind bars
  (`DifferencesBreakdown`), a bar showing its cause, fix and users
  (`GET /api/v2/known-issues/{id}/users`).
- **The Gmail check reads ahead** `VERIFY_GMAIL_WINDOW` (4) batch pairs of 10: one pair at
  a time took 8.7-11.5 h for a 39,756-message mailbox at a tenth of Gmail's quota.

**Every user is verified as they finish** (`verify_sample.verify_user`, started from
the end of `main.migrate_user`, gated by `VERIFY_ON_COMPLETE`, default on): a
bounded, evenly spaced sample (`VERIFY_SAMPLE_PER_SERVICE`, 25) of each service that
pass finished, compared against both tenants on two daemon threads of their own
(`main.VERIFY`), so a check never holds a migration worker and can never fail one.
The run drains the queue before it leaves its registration, so the job reads as
running while it checks. Results are one row per (user, service) in the account's
ledger (`user_verification`), served by `GET /api/v2/one-to-one` and shown on the
**One-to-one** page, which can also run it again (`POST .../run`, a job named
`verify`). Rules that must hold: a user nobody checked is `NOT_VERIFIED`, never a
blank; a check that could not be made is `INCOMPLETE`, never a pass; a sample says
how much of the user it covered; strays are only judged against the *whole* ledger,
so sampling never turns the rest of a migration into strays. `verify_sample.py`'s
CLI exits 0 whenever the check ran — a non-zero exit reads as a crash to
`run_watch`. A sample migration (`SAMPLE_LIMIT`) keeps its own `--verify-after`
report under `logs/quick/`. `reset_drive_ledger` clears a service's verification
with the items it describes.

`VERIFY_INCREMENTAL` (default on) keeps versioned source/target Gmail message inventories and a target Drive stray inventory in the account ledger. Gmail uses mailbox history IDs; Drive uses saved change page tokens. A missing/changed inventory or expired marker triggers a full read. Set `VERIFY_INCREMENTAL=0` to restore full inventory reads. Inventory read failures remain errors and keep the check `INCOMPLETE`.

**Every user is also tallied -- after the run, not as they finish** (default): a run
launched from the API ends with a `tally` follow-on (`api_server._start_tally_after_repair`)
that waits for the repair follow-on, then runs `tally.py` for every user as one `user-tally`
job; after a split run the DMS job tallies instead, once Google's import has finished
(`dms_migrate.py --until-done`). Inside the run it re-listed both tenants for each user
after every pass, on the one core the copy needed. `TALLY_ON_COMPLETE=true` brings back the
per-user hook (`tally.tally_user_and_save`, the same `main.VERIFY` queue). Either way: an *exhaustive*
count of every service on both tenants, not a sample — `tally.count_side` + `aggregate`
scoped to one pair, reusing exactly what `main.py tally` uses for the whole tenant, but
**never** writing `run_fidelity` (that stays the whole-tenant number the report's fidelity
section reads; a per-user pass overwriting it with one user's counts would corrupt it for
everyone else). Results are one row per user (`user_tally`, one row combining every
service — no per-service split, unlike `user_verification`), served by `GET /api/v2/tally`
and shown on its own **Tally** page, which can also run it again (`POST /api/v2/tally/run`,
a job named `user-tally` — deliberately not `tally`, so it never shares a slot or a log
file with the whole-tenant job behind the reports panel's "Run tally"). Verdicts: `COMPLETE`
(every service at or above the same parity bar `benchmarks.py`'s own `count_parity` check
uses, 0.999), `SHORT` (a service came up short), `UNKNOWN` (a tally ran but nothing could be
counted), `NOT_TALLIED` (nobody has, yet — never a blank). `reset_drive_ledger` clears a
user's whole tally row on any of its services being reset (there is no per-service slice
to preserve, unlike `user_verification`).

**What happens to an item after it lands is one step, `drive_engine._finish_item`**:
sharing, comments, then the modifiedTime those writes moved. `_landed` records the mapping before any of them, so a run killed between a copy landing in its folder and that write left an unmapped copy the next run copied again (33 extras on account 3); the copy is now adopted instead (`_take_placed`: same folder, name, type and the createdTime every copy carries, MD5 for a binary). Each stands alone (an
exception used to be logged at DEBUG by `_sync_with_fallback` and dropped, so the
time was never restored). **A comment written to a Doc or Sheet moves its
modifiedTime ~3 minutes later, to the comment's own write time** (measured on a
scratch tenant; a bare restore and a bare create never do), overwriting any
restore made in between — so `_verify_modified_times` checks only files that had
comments, and only after `MTIME_SETTLE_SEC` (240) since the last one, then puts back
what moved. **A sharing grant moves it at once, not later** (measured on the sandbox
target, 2026-10-10: a file's time jumps to the grant's, and a restore straight after holds
for at least six minutes), which is why every path that grants restores after
(`_finish_item`, `reapply_acls`). Both the native link rewrite and the late-bump check run
at the END of a user's Drive pass, so a stopped run skips them: a native copy is marked
`links_pass` PENDING when it lands and a resume re-queues it, and `repair.fix_modified_times`
checks any user -- not only DONE ones -- whose Drive moved since their OWN last check
(`mtime_checks`). Before those, the one-to-one check found 7,850 files with drifted times
and 62 Docs still linking to the source on the sandbox, 62 of the 65 users INTERRUPTED.
The ledger calls an item done the
moment it lands — before its sharing runs — so an item is marked `acl_pass` PENDING
first and cleared when the sharing has run; a resume finishes what is still pending
and does not re-attempt grants already decided. Only an interrupted item keeps the
mark, so a ledger from before it reads as finished, as it always did. **Rebuilding a
native Doc/Sheet/Slide by uploading exported bytes under the native mimeType (the
download/upload path's only way to do it) makes Drive ignore the requested
modifiedTime in the create call itself** — measured directly, unlike a plain upload
or a bare create, which both honour it. `_finish_item`'s restore only runs when
something else writes to the file afterward, so an unshared, uncommented native file
had nothing to ever trigger a correction; `_sync_native` now widens its create
`fields` to read back what Drive actually kept (free — already paying for the round
trip) and forces the restore via `force_mtime_restore` when it disagrees.
`gmail_engine._ascii_headers` sends a draft's non-ASCII headers as encoded words:
`drafts.create` reads raw 8-bit header bytes as Latin-1, one more layer of mojibake
per copy.

**Whether a tenant is ready is asked of Google, never taken from setup's result**
(`readiness.py`). Setup said "ok" twice when it was not: it verified a reused key as
the account's PREVIOUS tenant's admin (gorkhatweed.com "18/18 live" on a key it refused),
and a lapsed source still minted tokens while Drive answered 401. `readiness.check(settings,
side, purpose)`: an admin ON the configured domain; the key on file; every scope the run
requests mints as that admin; for a migration's source, every seed write scope REFUSED;
one real read per service the run uses; for seed, the sandbox flag; for migrate, whose
ledger it is. `None` = could not check = not ready. Shown on each setup card (Ready / Not
ready, the "is set up" banner only when Ready), `GET /api/v2/setup/readiness`, the CLI,
and `readiness.gate` before every migration (a definite failure exits 2 "NOT READY"; an
unknown is logged and the run goes on). Tests set `BITPORT_READINESS_GATE=0`.

**A ledger serves one pair** (`db.claim_for_pair`, called by every `main.py` command):
stamped with its pair (`ledger_pair`); a run for another pair archives it beside itself
(`migration.db.pair-<src>-<tgt>-<time>`, never deleted), starts fresh and switches that
account's mirror off. The same pair resumes. Tests point `MIGRATION_DB` at a temp file.

**Only Google is implemented** (`providers.py`). OneDrive for Business and Zoho
WorkDrive are scaffolds that refuse by name, and `tests/test_providers_scaffold.py`
fails if one is marked implemented while its operations are still stubs. No engine
imports it yet; its endpoints have never been run against a real tenant.

**Progress reporting must come from real state, never be simulated.**
`full_setup.py` and the seeder write `{pct, label}` checkpoints a poller
reads; `_job_progress()` in `webui.py` computes a percentage only when there
is a real counter to compute it from (e.g. `[done/total]` in the seeder's own
output) and returns `None` rather than guess. `--create-until-full` mode has
no knowable total by design (it creates accounts until Google's API itself
refuses one) — do not add a fabricated percentage for it, show a count
instead. A `0` percentage is meaningful and distinct from "no data yet";
frontend code must check `typeof pct === 'number'`, not truthiness.

**Migration progress is reported as counts, never averaged into one
percentage.** DONE/RUNNING/FAILED/PENDING states, and "items" vs "users",
are shown as separate figures — folding a partially-failed batch into one
number is the misreading `tui.py`'s own design notes (and the SPA that
followed it) are built to prevent.

**Frontend data comes from two independent sources that don't yet share a
model**: `api/client.ts` (polling, talks to webui.py's `/api/*`) and
`api/controlPlane.ts` (WebSocket + REST, talks to api_server.py's
`/api/v2/*`). A page or hook often has to read both (see
`hooks/useRunningJobs.ts`) and reconcile them itself — there is no unified
job-status endpoint yet.

**webui.py's only role check is `Handler._SUPERADMIN_ONLY`.** `_authorised()` asks only
that the caller is signed in, and scoping is per route (`_on_screen()`,
`resolve_target_account`). Every route that acts on the box itself -- its own tenant in
env.sh, keys/ and oauth/, its settings, its deploy target, every account's logs -- is listed
there and refused before it runs. Until 2026-10-09 none was, and any client account could
POST /api/deploy with include_credentials: every tenant's delegated keys, rsynced to a host
the caller named. `tests/test_box_routes_are_superadmin_only.py` fails on a new route that
names no account and is neither gated nor on its short HARMLESS list.

**Worker count is re-probed once per pass, not just once per process.**
`Settings.user_workers` used to be decided exactly once, at `Settings()`
construction (`resources.recommend()` against RAM measured at that instant),
and frozen for the rest of the process — including every later pass of an
`--ordered` run (drive, then mail, then the rest), each a separate
`run_batch()` call. A pass that started under memory pressure stayed stuck
small even after a later pass had room to grow into, and a mail/calendar
pass paid whatever pool size drive's heavier `download_upload` budget had
needed. `run_batch()` now re-probes via `config._auto("user_workers", ...)`
at the top of every call, unless the operator pinned it (`USER_WORKERS` env,
or `--workers`, which `main()` mirrors into that same env var so both paths
share one override signal). This does **not** resize a pool already
dispatching: `ThreadPoolExecutor` only spawns threads at `submit()` time,
and every pair for a pass is submitted in one batch in `run_batch()` —
mutating a running pool's `_max_workers` would be a no-op with nothing left
to submit. Re-probing between passes was the one place a fresh pool is
already built, so it was real, free adaptivity that nothing was claiming.
Mid-pass concurrency changes (a single drive pass against 300 users runs for
days) would need the dispatch loop restructured to a resizable gate instead
of submit-all, and that has not been done — scoped out as bigger surgery
than this pass-boundary fix, not as an oversight.

**The seeder's own Drive write pacing got the same fix the migration side
already had — proactive and cross-run, not just reactive.** `resources.
DRIVE_WRITES_PER_SEC` (a real measurement, but corrected by hand three
times already — see `SEED_LEAF_SECONDS`'s own comment, 1.18s → 5.4s →
15.0s round trips) sized how many leaf threads to run, and that was *all*
the pacing that existed: `retry_on_google_error` only reacted to a 429
after Google had already sent one, with no `AdaptiveRateLimiter` and no
cross-run memory the way `drive_engine._project_limiter` has. `seed_
sandbox._seed_drive_limiter` is that same fix, ported: one process-global
`AdaptiveRateLimiter` (Drive's write ceiling is per ACCOUNT — the tenant
being seeded — not per user, so every seeded user's leaf threads share the
one real budget regardless of how the seeder divides its own worker pool),
seeded from a previous run's discovery in the account's own ledger
(`rate_limiter_ceiling`, `tenant="seed"` — the same table and methods
migration's ceiling uses, a different row), `min()`'d against `SEED_
DRIVE_CEILING` the same way migration's never starts hotter than its
configured guard. `_retry_factory(settings, limiter=...)` is the one
place this is wired in — passed only at Drive call sites (`trim_filler`,
the storage top-up, the corpus builder, the corpus reset); Gmail/Calendar/
Chat/Contacts/Tasks call `_retry_factory(settings)` exactly as before, no
behaviour change, because none of them has a documented ceiling finding
behind it. `drive_write_qps`'s own migration-side counterpart (`config.py`,
a **fixed**, non-adaptive 3.0/sec `RateLimiter` for the per-account write
bucket, distinct from `_project_limiter`'s per-project one) is the same
shape on the migration side, and was checked against a live `server_side`
run and left alone deliberately: 97,340 `files.copy` calls, zero target-side
rejections, and per-user request rate around a fifth of the 3/sec it gates.
Nothing is near it, so an adaptive version would discover a ceiling nobody
is touching. Revisit only if per-user rate ever climbs toward 3/sec.

**What a live `server_side` run showed, and what changed because of it.**
Three things were measured against the running production migration
(`db.latest_metrics` on the account's own ledger, `ps -o nlwp`, `free -h`)
rather than reasoned about:
- **`metrics.py` reported "workers" as every thread name it had ever seen**
  (a `set` that only grew), not live concurrency: 304 against 195 real
  threads on the same process, because `drive_engine._open_file_pool`
  builds a fresh `ThreadPoolExecutor` per user and each pool's threads get
  new names. Now `threading.active_count()` at snapshot time.
- **`db._mapping_cache` held every user's whole `id_mapping` for the life of
  the process** — 834,937 rows across 235 users on that ledger, plausibly
  250–400 MB resident. Now a bounded LRU (`MAPPING_CACHE_USER_CAP`, 100
  users, `OrderedDict` touched on preload/hit/write). Per-user eviction on
  completion would be *wrong* (an ordered run's mail pass reads other
  users' Drive mappings hours later); a cap is *safe* only because
  `get_target_id` already falls through to SQL for an uncached user, so
  eviction costs a query, never a false "not migrated". The hit path now
  decides membership under `_cache_lock` — an unlocked check followed by an
  eviction was a `KeyError` in the first version (see
  `test_readers_racing_eviction_never_raise_or_answer_wrong`).
- **`resources.MIGRATE_FILE_SECONDS` was never a measurement** (1.33s, backed
  out algebraically from the old frozen `drive_file_workers=4`). Re-derived
  from per-label p50s weighted by calls-per-`files.copy`: 2.47s, so
  `migrate_file_workers()` now sizes 7 threads per user, not 4. The staging
  move (`files.update ... removeParents=staging`) had no label of its own and
  was proxied by `drive.files.update.mtime`'s p50; it is now labelled
  `drive.files.move`, so the next run can replace the proxy with a real
  number. The generic `drive` label is excluded — it mixes once-per-user
  staging setup and once-per-folder traversal with per-file work.
`HARD_CAP` (48) was checked and left alone: this box had ~1.6 GB available,
~40 workers at `server_side`'s 40 MB each — RAM binds below the cap already.

**`data-generator/conftest.py`'s `settings` must track `tests/conftest.py`'s.**
It had fallen behind by two lines (`drive_write_qps = 10_000`,
`mtime_settle_sec = 0`), so its one real-`DriveMigrator` test paced faked
writes at 3/sec and then sat in a real 240s `_verify_modified_times` sleep —
minutes at ~0% CPU that read as a hang. `pytest -o faulthandler_timeout=45`
is what found it; reach for that before guessing at a "stuck" test.

**A pass skips a user only on ledger evidence, never on an assumption**
(`main._services_already_done`). A DONE user with an empty `services_done`
used to be assumed to have run whatever was asked -- with a warning nobody
read -- and on account 3 that left 22 users with Drive migrated and zero rows
of mail, calendar, contacts, tasks or chat, indistinguishable on the Tally
page from users merely waiting on the DMS. Evidence is `SERVICE_EVIDENCE`
(SUCCESS rows of each service's item types), shared with `backfill-services`.
Shared drives now run inside every whole-tenant run (after Drive, before
mail) and repair re-creates a FAILED, unmapped one.

**The DMS runs unattended end to end** when `/etc/bitport/dwd.env` (root, 600) holds
both admins' console logins (`DWD_PASSWORD_TARGET`, `DWD_EMAIL_SOURCE`/`DWD_PASSWORD_SOURCE`):
the job signs in as the target admin (Xvfb `:99`), requests the connection, approves it
as the source admin (`dms_migrate.approve_as_source`: the "Request for authorization"
mail read over the source Gmail grant, the link LABELLED as the request -- every link is
a c.gle redirect -- an account chooser, then the consents page), presses Start import,
reads status every 15 min (`--until-done`) and tallies when Google reports it finished.
A DMS job survives a webui restart; `_EXT_SCRIPTS` lists it so the Jobs page can stop it.
Before building anything browser-driven here, look for the one-off script that already
did it (`dms_*.py`, `*_probe.py`) -- the approval was rebuilt once from guesses.

**Full scope, except Chat** (`fidelity.py`): every optional pass -- external-owned shares,
secondary calendars, groups, Gmail settings, calendar ACLs, rooms, comments,
contacts, tasks, SSO profiles, form links -- defaults ON in config.py. **Chat is OFF by default
(operator, 2026-10-31):** `MIGRATE_CHAT` defaults false, `--services all` expands without it
(`main.resolve_services`, `api_server._expand_all`, both via `config.chat_by_default`), and
naming `chat` or setting `MIGRATE_CHAT=true` still turns it on. Its findings are Chat API limits
(DM becomes a group chat, a bot cannot post or join -- `known_issues` chat.*). A run mints ONE token for every
scope and one ungranted scope fails every call, so: the launch probes each pass's extra
scopes and writes it on or off (`plan`, named in the launch detail); the run's own gate
(`main._gate_on_delegation`) tries scope_guard's unattended re-grant first and otherwise
switches off only the ungranted passes (`drop_ungranted`, exported to child processes via
`SCOPE_DROPPED`, which `_enable_selected_services` honours); and every other process's
`AuthManager` does the same check once before its first credential, in its own settings
only (never os.environ in the shared API process). There is no switch in the UI to
migrate less. Groups (before Drive) and rooms (before Calendar) are created
by the run itself (`main._before_passes`); calendar subscriptions are re-followed after
the last pass. `verify_scopes.every_toggle_scopes` must list every flag, or no wizard
grant ever includes its scope.

**One-to-one details now carried**: Drive `createdTime`, star, folder colour, custom
properties, download ban, "writers can share" (in the create/move call, with a retry
without them if Drive refuses -- `with_carried_fallback`) and a lock (applied last);
calendar guest permissions, `source`, typed out-of-office/focus/working-location events,
calendar-list colour/name/reminders, a new Meet link for a future meeting on its
organizer's copy; exact Gmail threads (`threadId`, one conversation at a time); Chat
`createTime` in import mode (falls back to "now" if refused), threads, reactions, DMs and
group chats, and a shared space migrated once (`db.claim`, the `tenant_claims` table);
contact photos. The per-user tally compares every mapped Drive item and reads `DIFFERS`
when counts agree but items do not.

**A pass can be split across OS processes** (`MIGRATE_PROCESSES`, `StartMigration.
processes`; unset = auto, re-sized at every pass by `main._auto_processes` -> `resources.
auto_processes`: one per core, cores shared with every job in `job_admission`, capped by
RAM at `PROCESS_BASE_MB` (41, measured) + a worker each; a number pins it). The box-wide
job cap is sized the same way (`resources.auto_job_cap`: one per core, RAM permitting;
`BITPORT_MAX_CONCURRENT_JOBS` pins it). `main._run_pass_in_processes` runs `main.py
run-shard` children, each a disjoint slice of the users (`MIGRATE_SHARD=k/n`), each
sized to 1/n of the RAM and of the learned project rate (`PROCESS_SHARE`). The parent
keeps the admission slot, the PASS markers, the memory watchdog and Stop (forwarded as
SIGINT); a child whose parent dies kills itself.

**A pair's end of life is policy, run hourly by the API** (`lifecycle.py`, `_lifecycle_loop`;
the operator's choices, 2026-10-04). Only an operator's click on Final Report → *Approve as
complete* approves a migration -- nothing approves one on its own (an automatic approval was
built and removed the same day, at the operator's word). Approval revokes every gcloud sign-in
on the box (`gcloud_signout`) and sets a teardown `TEARDOWN_DAYS`=30 later: each side's Cloud
project deleted and delegation revoked through `teardown_tenant.py`, signed in with the admin
login the setup kept (`StartFullSetup.keep_login`, default on → `admin_secrets.save_teardown_login`,
root-only JSON under `/etc/bitport/teardown/`), then the account's key files, the kept logins,
and gcloud. *Undo approval* stops the clock. It never acts while one of the account's jobs
runs, and never tears down a project or client another account's key uses
(`lifecycle.key_in_use`, which `_key_in_use` also answers) -- accounts share projects. A side
with no kept login is left and reported (incident), retried daily. A tenant that forbids creating Cloud projects (dharan.gov.np) has it turned ON by setup (`project_creation.py`, the Admin console checkbox -- no API exists; never a government tenant's since 16 Nov 2026: `run` refuses and setup names the checkbox for a person, and `scope_guard._console_login` offers no login for a government source, so no unattended re-grant or narrowing signs in there either) and recorded (`logs/<id>/project-creation-<side>.json`); it stays on while the migration runs and approval turns it back off -- by itself with a kept login, otherwise the Final Report asks for the admin password once (never stored). Every sweep also revokes
per-setup gcloud configs older than 24 h (a setup that died left them: one sat signed in as
an old tenant's admin from August to October).

**The mirror (`mirror.py`, the Mirror page) keeps a target in step with its source
after a migration**, from each service's own change feed, as a `mirror` job every N
minutes. Rules a live test on a sandbox user established (every scope mutated, then
checked on the target): a target version bump is **not** a conflict by itself -- Docs
re-anchors a commented Doc's comments minutes after Bitport writes it, bumping its
version and modifiedTime stamped with Bitport's own write time; a conflict needs a
rename, a move, or a write stamped after the mirror's record (`_edited_on_mirror`), and
Bitport's own late write only has the source's time put back next cycle (so the mirror
skips the engine's 4-minute settle wait). Every native it copies or re-imports gets its
links repointed (`_pending_native`) -- an edit is re-imported from an export that names
the SOURCE's files. An edit also carries new comments (a comment beside an edit reads as
the edit alone). The deletion cap is a percentage of the FOLLOWED users' mapped items, and
a mirror following chosen users never provisions a new source user (`not_followed`).

**What only a person can move is counted before a run and listed after it.** Sites, My
Maps and Jamboards have no copy and no usable export (Drive's own `exportFormats`: a Site
gives text only, the other two nothing), so they end `SKIPPED_UNEXPORTABLE` with the
file's name as the record's first line (`drive_engine._named`); Migration detail lists them
with source links and the header bell counts them (`api_server._uncopyable`). The source
scan's `mime_histogram` already counted them per user -- Migration detail's "Only a person
can do these" now shows that before a run (`_hand_work`), with what to do per type. A
Form copies, but no API can link the copy to its responses Sheet (`linkedSheetId` is
read-only), so the form-links pass (`MIGRATE_FORM_LINKS`, `forms.body.readonly` on the
source) records each pair as `form_link`/`RELINK_BY_HAND` and the same panel lists both
target copies to relink by hand (`_relinks`).

**Google's 750 GB a day is charged to whoever copies, so a shared drive is copied by its
own members in turn** (`DriveMigrator.copiers`, `SharedDriveMigrator.copiers_for`).
Measured on the sandbox pair (2026-10-09): a cross-org server-side `files.copy` is charged
to the source account that makes it -- not the target org, the drive it lands in, or
whoever moves it afterwards; uploads count too; the check is per copy and size-aware (a
copy that would not fit is refused, a 1 KB one still passes at the brim) and lands a little
under 750 GiB; moves are never charged (5-25 GB moves in every direction by accounts
already refused); a second account copied into the same drive while the first was capped.
It comes back 24 hours after each copy, not at a midnight (2026-10-10: refused at 05:55Z and 06:19Z, allowed at 06:34Z, a day after the 06:25Z copies), so `upload_ledger` keeps bytes per UTC hour and the guard sums the last 24 (`db.bytes_sent_24h`) -- it used to reset at midnight UTC, into hours more of refusals. A 25 GB server-side copy takes ~1 s, so for large files the cap is the only limit. The
refusal is `403 userRateLimitExceeded "User rate limit exceeded."` -- the same bytes as an
ordinary rate limit, no Retry-After -- so a copier whose copy still fails that way after the
whole retry ladder is spent for the next 24 hours (`DailyQuotaGuard.exhaust`: it also spends its
allowance outside our count) and the next takes the file. Copiers are the drive's members
who can copy any file (Manager, Content manager, Contributor) and are this tenant's users,
in that order; each has its own guard keyed by its address and is granted onto the staging
drive only when first picked; none left raises `QuotaExhausted` (the drive stops, no file
FAILED, the next run resumes). A user's own files still have one copier, the user, charged
to `quota`. A file bigger than a whole day's allowance reserves the whole day
(`_copier`: `min(size, cap)`), so only an account that has copied nothing yet today takes
it, and never through download_upload, which would need its size in disk here. Refused even then (none is
spent on it: the next would be refused too), or with nobody fresh, it goes up as one
UPLOAD instead (`_upload_streamed`): read from the source by byte range, 64 MiB at a time, straight
into one resumable upload as the target -- nothing on disk, and Google lets an upload under way finish
past its 750 GB. Measured live: 21 MiB/s through this host, ~14 h per TiB. Refused that too, it is left
`OVER_DAILY_CAP`, owed not SKIPPED, listed with what no API can copy
(`api_server.UNCOPYABLE`), and the rest of the drive goes on; the next run tries again. Every engine connection drops 308 from httplib2's redirects (`auth._http`): Google answers each upload
chunk but the last with 308, and until 2026-10-10 any upload over one 100 MB chunk died on its second. Each shared drive has its own staging drive (two migrate at once under the one
admin, and a shared one was deleted by whichever finished first), and the engine is handed
the member's *name* (`reader`), resolved per thread -- a client built on the caller's thread
was driven by the whole file pool.

**Batches exist only once Google's limit shows** (`cap_schedule.auto_plan`, `CAP_AUTO`, default on; 7 Dec 2026, operator): a plain migrate/delta run on an account with no plan is never batched up front. When a tick sees `CAP_STORM_FAILS` (40) `userRateLimitExceeded` refusals in 90 s of that run, from `CAP_STORM_USERS` (3) users -- or from every user it copied for in that window, when fewer -- it is the tenant's limit, not one user's: Bitport stops the run (audited `cap-schedule.stop`), cuts the users not yet DONE into batches sized to `CAP_DAILY_GB`, sleeps until `wake_time`, and runs them in turn. After the last batch it is a plain run again; a later run that meets the limit again re-plans. A plan a person makes (`POST /api/v2/cap-schedule plan`) still runs as before.

**While Drive sleeps at the limit, mail with Drive links goes early only when it is whole** (7 Dec 2026): the sleep work (`sleep_services`: `contacts`, `tasks`, `link_rewrite`, all set on an auto-plan) now includes `dms_link_rewrite.py --complete-only --apply` for users whose mailbox count verdict says the DMS delivered. It rewrites an email only when EVERY Drive id it names already has a copy; otherwise it leaves it, because a rewritten email is recorded as done and a half-rewritten one would keep its other links on the source forever. The final plain pass takes the rest. Sleep work is stopped when the wake time comes while it still runs (`cap_schedule.tick`), so a slow rewrite (21 of 298 mailboxes in 34 min on a. -> b.) never holds a Drive batch. Why link mail cannot simply go first: a link can only be rewritten once its file exists on the target, and Drive copies folder by folder, so what can go early is exactly what has landed. Copying the files mail links to ahead of the rest (a targeted pass) is not built.

**Drive under a daily copy limit runs as a schedule of batches, decided by `cap_schedule.py`** (a. -> b., Dec 2026: Google refused
copies tenant-wide once ~1.1 TB had been copied in a rolling 24 h; probed, the limit is on copies made on the SOURCE tenant, not
on uploads or on the target). `POST /api/v2/cap-schedule {action: plan}` cuts the users still not DONE into batches sized to
`CAP_DAILY_GB` (700; the margin is deliberate) from the newest source scan, largest first; `pause`/`resume`/`clear` the rest;
`GET` shows it. The API's `_cap_schedule_loop` (every `CAP_SCHEDULE_SEC`, 60; 0 = off) calls `tick()`, which only decides:
start the next batch as a Drive-only `migrate_start` for those users; stop it (SIGINT, a kill after 90 s; audited as
`cap-schedule.stop`, which `run_watch.STOP_ACTIONS` reads as a Stop, never a crash) when `CAP_STORM_FAILS` (40) copies are
refused in 90 s; sleep until the first burst of copies in the last 24 h has aged out (`wake_time`; written to the ledger,
so a restart resumes the sleep); try a run that ended with users left again after 5 minutes, five tries, then leave them for
the final full run. A person's Stop pauses it; nothing restarts it but a person. It never starts beside another migrate/delta
job of the account. The state is two tables in the account's own ledger (`cap_batches`, `cap_state`); an account with no plan
costs the loop one read-only query. It also holds back while a deploy waits (`WAIT_FOR_GAP=<min> ./sync_vps.sh` touches
`logs/deploy_pending` on the box while it waits for no job, and removes it when it ends -- the same flag the repair backlog yields
to), and while it sleeps at the limit it runs `sleep_services` (contacts, tasks; Gmail settings ride along with `mail_mode=dms`, no
DMS follows) once per sleep for DONE users who lack them -- never calendar, whose events link to files not copied yet.

**Past the daily copy limit: a relay on another host, in phases** ([docs/tasks/cloud-vm-plan.md](docs/tasks/cloud-vm-plan.md), 7 Dec 2026). Uploads are not counted against the source's copy limit, so `drive_relay.py` on a cloud VM (GCP free e2-micro, a./b. keys only, Tailscale + a token, `systemd/bitport-relay.service`, never enabled on the box) streams a file source -> target and answers with its id; the box keeps the ledger. With `DRIVE_RELAY_URL` + `DRIVE_RELAY_TOKEN_FILE` set, `_upload_streamed` and every download-and-upload binary go through it, and `RELAY_ABOVE_BYTES` sends large files there before any copy so the allowance buys small ones; unset, nothing changes. Route 2 (a copy made by the target user of a briefly shared source file) is a probe only (`limit_probe.py --pull`, at a cap stop; never on a protected source). **A file no API can copy is hand work, not a mapping gap** (`migration_acceptance.HAND_WORK`, `SKIPPED_UNEXPORTABLE` only): one My Map failed c09@ five batch tries.

**An incident closes on evidence, and a recurring one has one standing instance** (`run_watch._cleared`, `sweep_cleared`): a held
user (`dms_user_held`) closes once the DMS has delivered their mailbox (newest count verdict, after the hold, is fine); a DMS that
exited 2 closes when every mailbox its own count check blocked now counts fine (never if it exited 2 for a reason that check does not
show); `pass_unexplained` closes like `failing` -- none of its failures is left in the ledger; and an older incident of one
recurring condition (same kind and fingerprint, for the kinds in `_SUPERSEDABLE`) is superseded by the newest. 62 were open on
a. -> b. before these; 7 after, each with its reason in the note.

**A mailbox the DMS left short is explained, then named, then (a handful) repaired** (`mail_completion.compare_mail_counts`): the
welcome mail, then the source's repeated Message-IDs (`SOURCE_DUPLICATES`); what is still missing is read against the target by
Message-ID, listed in `missing`, and copied by the engine's missing-mail recovery (source read-only) when at most
`MAIL_GAP_REPAIR_MAX` (25) -- `REPAIRED_MISSING` -- and only named beyond that: bulk mail is the DMS's, never the engine's.
`explain_user_failure` names target accounts that hold a seat outside the migration when a user cannot be created for want of a seat
(`tenant_capacity.seat_holders_outside_migration`). Ops commands: `scripts/ops/make_admin.py`, `speed_check.py`, `limit_probe.py`
(re-baselines the source guard after writing to a sandbox source).

**"Where are we" is one answer, `status_view.py`** (`GET /api/v2/status`, the **Status** page): plain words from the account's own
ledger -- accounts moved / being moved / needing a second pass, files, folders and emails counted, stage cards (files, email,
calendar/contacts/tasks, final checks, sign-off), a progress chart from real timestamps (an account is counted at the hour its last
file landed, so a later contacts-only pass does not move it), recent activity, and the accounts list. It says what has MOVED, never
how, and gives no dates for what has not happened. A superadmin alone also gets `internal` (running jobs, the daily-limit
schedule, open incidents); a client is never sent it, and `tests/test_status_view.py` pins that.

**`TRANSFER_MODE=move` moves the file itself, not a copy** (`DriveMigrator._sync_move`):
hop 1 as its owner (a shared drive's Manager: `copiers_for(managers_only=True)`) out of the
source into the staging drive, hop 2 as the target (`_out_of_staging`, shared with the copy
path). One id on both sides -- `id_mapping` source_id == target_id is how every guard
recognises a moved file -- its own revisions and comments (`_finish_item(comments=False)`),
no bytes, so no 750 GB reservation. The source read-only guard grants exactly one more
write, in this mode only (`allow_copy_into(..., moves=True)`: a files.update into its own
staging drive changing nothing else). Needs the source admin's "Distributing content outside
of <org>" set to Anyone or its own users AND an edition that allows moving content to
another organisation's shared drive (`drive_engine.MOVE_OUT_NEEDS`). Measured 2026-10-10 on the
sandbox pair -- two separate Business Starter customers, the setting already at Anyone on both:
refused with 403 insufficientFilePermissions for an admin and a plain user alike, while the
same move inside one organisation went through; Google lists the cross-organisation control
for Enterprise and Education editions. Every other route was refused too -- a source shared
drive in the middle, moved out by either admin, an ownership transfer, a pending owner -- so on
such an edition only a copy crosses. So was the operator's own procedure in every variation
tried (the source drive made by the source user or its admin; the target user its Manager or
Content manager, then its only member; into the target's My Drive, a folder in it, or a new
target drive; a file or a Google Doc; at once and up to 30 minutes later; API and Drive web UI),
and the reverse direction. Google's `canMoveItemOutOfDrive` reads True for that Manager all the
while, so it cannot stand in for the probe; a refused Google Doc can take ~5 minutes to answer;
and the API will not take a folder into a shared drive at all (403
teamDrivesFolderMoveInNotSupported) -- move mode moves files and re-creates folders. The
cross-org hop has never run live, and cannot on that
pair: `main._gate_on_move` runs `move_preflight` (a 1-byte probe moved and deleted) before
anything moves and exits 2, "MOVE REFUSED: ...", otherwise. `MOVE_PENDING` is written before
a file leaves the source, so `_resume_moves` (run start) finishes one a stopped run left
between the hops: the walk cannot find it on the source any more. Sharing comes with the
file: `_sync_acls` reads it on the target, skips grants already there, and
`_drop_replaced_source_grants` removes a source account's grant only once its mapped target
account holds one (`SOURCE_GRANT_REPLACED`), so nobody loses a file before they arrive.
Because the target then holds the only copy: the mirror never proposes or applies a moved
file's deletion (`mirror._moved`), undo leaves a moved user's Drive and its ledger rows
alone, verify checks a moved file on the target only, and the tally adds moved files back
into what it expects (`tally.moved_by_user`) -- they leave the source's count. Never a
fallback in either direction, and what runs after keeps the choice: repair re-runs a moved
user's Drive as a move (`repair.retry_drive_stragglers` -- the end-of-run repair otherwise
runs in the API's own mode, a copy), and a mirror always copies (`mirror.Cycle` turns
`move` into `server_side`: a move would take each new file away from the person still
working on the source). The API refuses `transfer_mode: "move"` without
`confirm_move: "MOVE"`; only the full-run dialog offers it.

**`move_back.py` undoes a move** (Maintenance > Move back, confirm "MOVE BACK"; `--dry-run`
first). The same two hops reversed, through a staging drive the SOURCE admin makes on the
source (`<prefix>-BACK-USER-<who>` or `-BACK-DRIVE-<source drive>`, both movers organizers):
hop 1 as the file's holder on the target (its owner, or the target admin for a shared drive),
hop 2 as its owner on the source (a Manager for a shared drive) into the folder it came from --
folders were never moved, so `id_mapping` maps the target folder back to the source one; a
folder since deleted puts it at its owner's root (only on 404: any other refusal leaves it in
staging). No pending record: every file is looked up first (the target holder can see a
back-staging drive; the drive's name says whose), so a stopped run is simply run again.
Sharing reverses `_drop_replaced_source_grants` (TARGET_GRANT_REPLACED). On success the
mapping is forgotten and the file reads MOVED_BACK, so undo can then clear the empty target
folders and the rest. Needs the TARGET admin's distributing setting (`move_preflight(back=True)`);
refuses while the mirror follows those users -- it would copy every file straight back.

**Run failures are named, and every run teaches Bitport** (`known_issues.RUN_KINDS`, shown on
Migration detail under "What the N failures are" with open / fixed / automatic). Each kind has
its cause, fix and whether Bitport repairs it on its own; "fixed" counts come from
`item_retries` (a FAILED row later replaced). dharan → s. (2026-10-25) named all 194:
- **Resource keys** (`resource_keys.py`): an older file shared by link, reached through a folder
  shared in from outside, opens by id only with its key -- without it Google answers 404 "File
  not found" for the file, its permissions and its comments. Every source read goes through
  `auth.ReadOnlyDrive`, which asks listings for `resourceKey`, keeps keys in the ledger
  (`resource_keys` table) and sends `X-Goog-Drive-Resource-Keys` on every later read; repair's
  `retry_unreadable_reads` re-reads shares and comments of files already copied.
- **Disk** (`housekeeping.py`, the API's `_housekeeping_loop`): download-and-upload stages files in
  scratch; a failed download now removes its file (`DriveMigrator._download_via`), stale unopened
  scratch is swept every 15 min, the journal is trimmed at 85% and an incident opens at 90%; the
  header shows Disk. A full disk failed every ledger write; `db.write` now keeps the real error
  instead of "cannot rollback - no transaction is active".
- **Forms**: an image whose address only the source can fetch ("Failed to fetch image from
  source_uri") sank the all-or-nothing rebuild; it retries without such images and names them.
- **Comments are keyed by file** (`migration_comments.reconcile`): ids are unique within one file
  only, and two copies of a Doc shared one.
- A failed acceptance says which findings, by kind (`known_issues.user_reason`).

**A target's storage is checked before a run** (`tenant_capacity.py`, `GET /api/v2/setup/capacity`,
shown on each Setup card): a known limit of 0 refuses any run; a whole-tenant run is refused when
the target's free space -- projected with one share per account the run will create -- is under the
source's use. mdharan.com read 0 on all 46 accounts (suspended), s. 32.2 GB for its one account.

**A superadmin sees every account** ("Viewing account" in the header; `?account=` on Setup,
Migration detail, One-to-one, Verification, Jobs; actions on another account's Setup are off, its
"Check again" stays). Admin → Accounts → "Use a key…" gives an account a key already on the box
(`POST /api/v2/setup/reuse-key`, superadmin, never overwrites a different key, the same key
completes its domain and admin, either side). The control-plane database is never an account's
ledger: `control_plane_db._db_path` ignores a `MIGRATION_DB` under `data/accounts/`.

**The server-side copy safety test** (`copy_safety.py`, card on Migration detail): copies a few files
of each type server-side into its own staging drive on the target and reports, per type, whether
anything changed on the copying side. Refuses a government source; touches the source only with
list and files.copy (through `ReadOnlyDrive`); cleanup deletes only its own target drive.

**Forms are relinked to their responses Sheet** by repair's "form links" step (`form_relink.py`,
the target admin in each Form's Responses tab, the Sheet's URL pasted into the picker; no API can).
Google then adds an empty "Form Responses" tab to the Sheet, which the check names
(`drive.form_relinked`).

Open work and the handoff to Codex: `docs/CODEX_HANDOFF.md`.
