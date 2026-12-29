## Start here after a context reset

- [docs/OPERATIONS.md](docs/OPERATIONS.md): the boxes and how to reach them, how to deploy to each (l3novo's files
  are not HEAD: patch only the approved commit), dharan's Drive-only Mirror (held deletions: check each on dharan
  first), the campaign's F-family status, Google limits measured here, the watcher script.
- [docs/CODEMAP.md](docs/CODEMAP.md): every module, script, page and unit with what it does, generated from the code
  (`python3 scripts/codemap.py`; `tests/test_codemap_is_current.py` fails when a module is missing).
- [docs/CAPABILITIES.md](docs/CAPABILITIES.md): what Bitport can already be told to do, generated from the code:
  every UI page, all 195 API endpoints (with the permission each needs), every command-line tool's flags, every
  environment setting and its default (`python3 scripts/capabilities.py`; `tests/test_capabilities_is_current.py`
  fails when stale). Grep it before building anything: it probably exists.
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
.venv/bin/python -m pytest tests/ -q -n auto --dist worksteal   # full suite, on every core (2-3 minutes; one core: 5+)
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

Moved to [docs/CODE_GUIDE.md](docs/CODE_GUIDE.md) section 8 (14 Dec 2026). Read the note there before changing
anything it names; `grep -n '<words of the title>' docs/CODE_GUIDE.md` finds one. Titles:

- Two Python versions matter
- Per-tenant isolation is by directory, not by column
- Domain-wide delegation is granted per service-account client ID, not per account or per domain
- Seed and migrate each have their own key on the source, each delegated exactly its own scope set
- `domain_guard.py` protects every domain a setup wizard has ever configured, automatically, from the seeder and reset/wipe tooling
- A domain ever configured as a source stays protected, from every account, permanently
- A subprocess launched by `webui.py` or `api_server.py` does not reliably survive a restart of its parent's systemd unit
- Stop is cooperative, and only looks between items
- The dead man switch (`deadman.py`) is a real, destructive automation
- A run is watched, judged and reported without anyone asking
- The A/B benchmark (`ab_transfer.py`, Benchmarks page) ranks arms by errors, then speed
- What a 1:1 check downloads, and what it does not (measured 2026-10-31, esc.mrc: 84 -> 23 min, same verdicts)
- What no single run watches is watched by `oversight.py`
- A deploy can wait for the repair backlog, so the backlog yields to one
- Handling an incident
- Who moves the mail is a per-run choice (`mail_mode`), and full mail runs default to `split` (30 October operator change; see latest handoff)
- A split mail pass replaces a DMS copy that still carries the source links
- Repair also rides along on its own, on any real (non-dry) run
- An ordered run also repairs itself between the Drive pass and whatever comes next
- The rate limiter now learns from the first quota rejection, not only the last
- The rate limiter's ceiling is discovered once and then permanent, not a number it keeps probing past
- A real crossing is one event, not one per concurrent worker that happened to be mid-flight when it landed
- A discovered ceiling survives the process that found it
- The production default for how Drive content moves is `server_side`, not `download_upload`
- A government source is read-only by Google's refusal; "exact copies" is the operator's switch out of that, and it can write to the source without Bitport asking
- A share with a colleague who has no target account yet is owed, not lost
- The source is indexed when a pair is ready
- `reset_target` also trashes Google's own welcome mail
- One-to-one findings are repaired on their own, and every fix is recorded per kind
- Every user is verified as they finish
- Every user is also tallied -- after the run, not as they finish
- What happens to an item after it lands is one step, `drive_engine._finish_item`
- Whether a tenant is ready is asked of Google, never taken from setup's result
- A ledger serves one pair
- Only Google is implemented
- Progress reporting must come from real state, never be simulated
- Migration progress is reported as counts, never averaged into one percentage
- Frontend data comes from two independent sources that don't yet share a model
- webui.py's only role check is `Handler._SUPERADMIN_ONLY`
- Worker count is re-probed once per pass, not just once per process
- The seeder's own Drive write pacing got the same fix the migration side already had — proactive and cross-run, not just reactive
- What a live `server_side` run showed, and what changed because of it
- `data-generator/conftest.py`'s `settings` must track `tests/conftest.py`'s
- A pass skips a user only on ledger evidence, never on an assumption
- The DMS runs unattended end to end
- Full scope, except Chat
- One-to-one details now carried
- A pass can be split across OS processes
- A pair's end of life is policy, run hourly by the API
- The mirror (`mirror.py`, the Mirror page) keeps a target in step with its source after a migration
- What only a person can move is counted before a run and listed after it
- Google's 750 GB a day is charged to whoever copies, so a shared drive is copied by its own members in turn
- Batches exist only once Google's limit shows
- While Drive sleeps at the limit, mail with Drive links goes early only when it is whole
- Drive under a daily copy limit runs as a schedule of batches, decided by `cap_schedule.py`
- Past the daily copy limit: a relay on another host, in phases
- An incident closes on evidence, and a recurring one has one standing instance
- A mailbox the DMS left short is explained, then named, then (a handful) repaired
- "Where are we" is one answer, `status_view.py`
- `TRANSFER_MODE=move` moves the file itself, not a copy
- `move_back.py` undoes a move
- Run failures are named, and every run teaches Bitport
- A target's storage is checked before a run
- A superadmin sees every account
- The server-side copy safety test
- Forms are relinked to their responses Sheet
- A domain switch, who does what
- A person's mail can go to its own account (User map)

Open work and the handoff to Codex: `docs/CODEX_HANDOFF.md`.
