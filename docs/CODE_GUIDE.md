# Bitport — Code Guide

A Google Workspace tenant-to-tenant migration tool: Drive, Gmail, Calendar,
Contacts, Tasks and Chat, from one Workspace domain to another, using
domain-wide delegation on both sides.

This guide is written for someone who has to change or operate the code. It
favours *why* over *what*, because the what is readable from the source and
the why is where the traps are.

---

## 1. Running it

Three front ends over one engine.

| surface | entry point | for |
|---|---|---|
| CLI | `main.py <command>` | operators, scripting, the real workhorse |
| Web (SPA) | `api_server.py` + `migration-webui/` | SaaS clients and operators |
| Terminal UI | `tui.py` | live watching; reads `migration.db` directly, independent of both web backends |

```bash
# the usual sequence
./.venv/bin/python main.py init-db --auto-map --include-missing
./.venv/bin/python main.py provision-users --tenant target --dry-run
./.venv/bin/python main.py migrate --account-id 7
./.venv/bin/python main.py delta   --account-id 7 --days 2
./.venv/bin/python main.py verify  --account-id 7
```

`--services` defaults to `all`. `--account-id` selects a tenant pair in the
multi-tenant SaaS mode; without it the legacy single-tenant config is used.

---

## 2. Architecture

```
                 ┌───────────────────────────────────────┐
  CLI  ─────────▶│  main.py    orchestration, dispatch    │
  API  ─────────▶│             worker pool, watchdogs     │
                 └──────────────┬────────────────────────┘
                                │
        ┌───────────────────────┼───────────────────────┐
        ▼                       ▼                       ▼
   drive_engine           gmail_engine          calendar/contacts/
   (the big one)          chat_engine            tasks engines
        │                       │                       │
        └───────────────────────┼───────────────────────┘
                                ▼
              auth.py  ── delegated clients, per tenant
              resilience.py ── retry, rate limits, quota guard
              db.py    ── the ledger (id_mapping, audit_log)
```

**The ledger is the product.** `id_mapping` makes every operation idempotent
and every run resumable; `audit_log` is the record of what was attempted and
why it failed. Most of the hard-won behaviour in this codebase is about
keeping those two honest.

---

## 3. Module reference

### Core engine

| module | purpose |
|---|---|
| `main.py` | Orchestration and CLI. Worker pool, per-user dispatch, memory watchdog, metrics flusher, ledger preflight. |
| `db.py` | The ledger: `id_mapping`, `audit_log`, `identity_map`, `upload_ledger`, `run_metrics`. Schema plus in-process mapping cache. |
| `auth.py` | Domain-wide delegation for both tenants. Hands out per-thread API clients (httplib2 is not thread-safe). |
| `config.py` | Every tunable, the scope lists, and machine-derived defaults via `resources.py`. |
| `resilience.py` | Retry/backoff, `RateLimiter`, `AdaptiveRateLimiter`, and the persisted 750 GB/day upload guard. |
| `resources.py` | Sizes worker pools to the actual host: usable RAM, cgroup limits, swap pressure. CPU deliberately excluded. |
| `metrics.py` | Per-request latency and throughput, recorded where every Google call passes. |

### Per-service engines

| module | notes |
|---|---|
| `drive_engine.py` | The big one. Recursive mirror, three copy strategies with fallback, ACL translation, comments, shortcuts, staging drives. |
| `gmail_engine.py` | `messages.insert`, label mapping, drafts, filters. |
| `calendar_engine.py` | `events.import_`, preserving original ids. |
| `contacts_engine.py` | People API. Strips source-tenant metadata before insert. |
| `tasks_engine.py` | Task lists and tasks. |
| `chat_engine.py` | Spaces, memberships, messages. Import mode. |
| `shared_drives.py` | Shared Drives, which the per-user engines cannot reach. |

### Setup and provisioning

| module | purpose |
|---|---|
| `full_setup.py` | One tenant, one call: project → APIs → service account → key → DWD → verify. |
| `provision_gcp.py` | The Cloud side from nothing: projects, APIs, service accounts, keys, IAM. |
| `dwd_helper.py` | Automates the one DWD step Google gives no API for, via Playwright. |
| `gcloud_browser_auth.py` | Authenticates `gcloud` itself non-interactively as the same admin. |
| `provision.py` | Creates user accounts via the Directory API. Only ever `users().insert()`. |
| `ensure_apis.py` | Are the Cloud APIs this migration calls actually enabled? |
| `verify_scopes.py` | Which DWD scopes are *actually* authorised, one at a time. |
| `scope_guard.py` | Refuses to start a run that will die on a missing scope. Only Google's own refusal is one: no answer (`ok` None) is waited out, and never signs in, rewrites a grant or switches a service off (lesson 220). |
| `oauth_store.py` | Tenant-wide OAuth credentials, for the admin-consent path. |

### Verification and repair

| module | purpose |
|---|---|
| `verify.py` | Post-migration comparison, source vs target. |
| `ledger_verify.py` | **Does the ledger still describe reality?** Catches target accounts recreated since the ledger was written. |
| `acl_audit.py` | Proves, file by file, that share access survived. |
| `acl_reconcile.py` | Resolves ACL failures the target says are no longer failures. |
| `resolve_failures.py` | Re-attempts `FAILED` rows with more context. |
| `coverage_audit.py` | Which supported data types does this source actually contain? |
| `contract_probe.py` | Checks the assumptions `tests/fakes.py` encodes against the real APIs. |
| `repair_modified_times.py` | One-off repair for data migrated before the modifiedTime fix. |

### Reset and teardown

| module | purpose |
|---|---|
| `reset_drive_ledger.py` | Clears a user's Drive resume state so a re-run actually re-runs. |
| `reset_target.py` | Empties the target of migrated test data for a rehearsal. |
| `undo_migration.py` | Deletes exactly what a migration created, using `id_mapping` as the manifest. |
| `teardown_tenant.py` | The reverse of `full_setup`: delete the project, revoke delegation. |

### Control plane and UI

| module | purpose |
|---|---|
| `api_server.py` | FastAPI + WebSocket control plane. The SPA's backend. |
| `control_plane_db.py` | Ledger access shaped for the control plane. |
| `accounts_auth.py` | SaaS accounts: signup, login, sessions, per-account data dirs. |
| `job_admission.py` | Cross-account admission — `MAX_CONCURRENT_TENANT_JOBS` on a shared box. |
| `user_claims.py` | Who migrates which user, when more than one machine is working. |
| `fleet_agent.py` | Heartbeat from each node. |
| `webui.py` | The older browser front-end (legacy dashboard). |
| `webui_spa.py` | JSON payloads shaped for the React app. |
| `tui.py` | Curses dashboard. Reads `migration.db` directly. |
| `migration-webui/` | React 18 + MUI SPA. |

### Measurement

| module | purpose |
|---|---|
| `inventory.py` | Counts everything per user before a byte moves. |
| `tenant_inventory.py` | Accounts per tenant and data per account. |
| `discovery.py` | Pre-migration discovery scan. |
| `benchmark_run.py` | Wipes, re-migrates, measures and *judges* a Drive run. |
| `ab_transfer.py` | `server_side` vs `download_upload` on the same corpus. |
| `test_report.py` | Runs the suite, parses JUnit, serves it to the UI. |

---

## 4. Data model

```sql
identity_map   source_email → target_email, status, services_done, status_at
id_mapping     (source_user, source_id, type) → target_id
audit_log      every attempt: status, error_message, bytes_moved, timestamp
upload_ledger  bytes sent per target user per UTC day (the 750 GB cap)
run_metrics    process-wide latency/throughput samples, last hour
```

Two distinctions that matter constantly:

- **`id_mapping` is what currently exists. `audit_log` is what was ever
  attempted.** They diverge exactly when the target loses data the ledger
  still claims — which is what `ledger_verify` exists to detect.
- **`identity_map.status` is per user; `services_done` is per service.** A
  phased run that finished Drive once marked everyone DONE, and every later
  phase skipped them all.

---

## 5. Invariants worth not breaking

These are each the residue of a real incident.

**Never average DONE / RUNNING / FAILED / PENDING into one percentage.** They
coexist in every real run and mean different things. Show counts.

**A skip is not a failure.** `SKIPPED_UNEXPORTABLE`, `SKIPPED_EXPORT_TOO_LARGE`,
`SKIPPED_NO_PERMISSION` are decisions. Colouring them red teaches people to
ignore red.

**`log_audit` upserts on `(source_user, item_id, item_type)`.** A later
SUCCESS overwrites an earlier FAILED. Without this the ledger keeps every
stumble and none of the recoveries — one run reported 127,852 failed ACLs on
files whose sharing was completely intact.

**Rate limits are scoped like the quota, not like the code.** A per-user
bucket does nothing about a per-project quota. And a batched call costs *N*
quota units, not one — charging a 20-grant batch as a single token let the
real rate run 20× over the configured ceiling.

**Never let a bare `except Exception` stand in for a value.** Twice in one
day this hid a real defect: a missing `import time` silently downgraded every
worker pool, and an invented function name rendered as a tidy error string
instead of the 500 that got it fixed. Catch what you expect; let bugs surface.

**Sizing constants must derive from their inputs.** `MB_PER_WORKER` was 320,
sized for a 100 MB download chunk that had since been pinned to 8 MB. The
comment explaining the derivation sat directly above the stale number.

**Deleting a Workspace user deletes their Drive and Gmail.** Recoverable for
20 days. Recreating an account with the same address does *not* restore
anything, and leaves the ledger pointing at items that no longer exist.

---

## 6. Operations

```bash
# deploy (rsync + systemd restart + frontend bundle prune)
./sync_vps.sh root@<ip> /root/migration ~/.ssh/<key>

# is the ledger still true?
python main.py --account-id N verify-ledger            # report
python main.py --account-id N verify-ledger --reopen   # forget stale mappings

# what is the box doing
python main.py --account-id N report
python tui.py
```

Services on the VPS: `bitport-api` (8090), `bitport-webui` (8080), fronted by
Caddy. A migration started from the CLI registers itself in `active_jobs`, so
the dashboard and the concurrency cap both see it.

---

## 7. Testing

```bash
./.venv/bin/python -m pytest tests/ -p no:randomly     # ~1,640 tests, ~3 min
cd migration-webui && npx vitest run                   # ~121 tests
```

`tests/fakes.py` is a hand-written fake of the Google APIs. It is load-bearing
and it has been wrong: `corpora="drive"` once ignored the caller's query,
which made a shared-drive walk recurse until it hit the depth limit.
`contract_probe.py` exists to check the fake's assumptions against the real
APIs.

Two habits this codebase learned the hard way:

- **Assert behaviour, not source text.** Tests that did `src.index("...")`
  broke on formatting and passed on real bugs.
- **Check that a guard can fail.** A test written to catch a bug, that passes
  when the bug is reintroduced, is worse than no test.

## 8. Architecture notes that span multiple files

Moved here from the root CLAUDE.md on 14 Dec 2026 (it was ~23k tokens loaded into every session). CLAUDE.md keeps a one-line index of these titles.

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
shown on the Benchmarks page only: since 17 Nov (e0f81d0) a new run that names no mode is split mail and
server_side Drive whatever the benchmark won (`_default_mail_mode`). Each arm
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
- **The Drive repair gives back what was lost and leaves what a person chose** (lesson 267): a name, a place, content,
  comments and access given there stay. `finding_repairs.recopy_missing_drive` forgets the record of what Google confirms
  gone, of all that lay in it (`id_mapping.parent_target_id`) and of Bitport's shortcuts to it, then runs one delta: the
  person's own, or `shared_drives.follow` for a shared drive. On an item that is there it opens or closes the folder first,
  then gives the shares that are the item's own (`DriveMigrator._own_shares`, as a run does), then the settings, the lock
  last. Nobody owns what is in a shared drive, so there `shared_drives.repairable` decides: a drive Bitport migrated and
  still has its account in (to an outsider everything in it reads as deleted), and by itself only while nobody works there.
- **What lies in a shared drive is opened as somebody who is in it** (lesson 268). The ledger keeps a drive and its items
  under one person, mostly the administrator, who need not be in it, and to whoever is not, Google answers 404 for
  everything in it: "deleted". So nothing may ask Google for an item on a person's records with
  `auth.source_drive(person)` alone: `shared_drives.Inside(auth, db, settings, person, target)(item)` gives the `auth` to
  use, the same one for what lies in no shared drive. It raises where nobody can be asked; that is unknown, never "gone".
  The check does it in `Verifier._inside`, which also names once, on the drive, what the two drives' members differ in
  (every file in a drive lists its members too). `useDomainAdminAccess` opens a drive's own record and members, never an item.
- **A file closed to downloads, and what Google gives to nobody** (lesson 270). The sharing dialog can forbid downloading,
  printing and copying to viewers, and since 2025 to editors too. `drive_engine.closed_to` reads the file's OWN ban
  (`downloadRestrictions.itemDownloadRestriction`): in a shared drive with a ban `copyRequiresWriterPermission` is true of
  every file in it. The ban for editors can only be set on a file that exists, so `_finish_item` puts it on with the
  modified time, in one of its two forms and never in both (`_as_written`). A file that reads canDownload=false is
  recorded by name with what to do (`config.no_copy`) and comes with the next catch-up once it is allowed; a Site, a My Map
  or a Google Earth project reads so to its own owner. `config.BY_HAND` is the only list of those types.
- **A star and a folder's colour are one person's own** (`drive_engine.PERSONAL`, lesson 269), never the item's: Google says
  of the colour that "it only applies to your version of Drive". On what somebody owns they come with the item. A colleague's
  item, or one in a shared drive, is migrated in somebody else's name, so `repair.carry_marks` puts each person's on as that
  person after every Drive pass: once (`starred:<copy>`, `folderColorRgb:<copy>` among the carried settings), and only where
  the copy shows none. In a shared drive nothing reads, writes or compares either as the drive's.
- **Directory profiles are reported, never a block**: `run_batch` still migrates a user
  whose profile could not be synced (the operator's rule, 2026-10-23).
- **A run leaves what somebody changed in the new Workspace's profiles** (lesson 225): `user_profiles` keeps a mark per
  field of what it carried (`changed_there`), and a field that no longer matches its mark is theirs. That holds for a
  catch-up, for who is finished already in a full run, for the check (a note, not a difference) and its repair; the
  operator's *Sync target profiles* puts everything back. Google never gives a photo back as it was written, so a photo
  goes over again only when the old account has a new one. A licence missing where the mail already came over was taken
  away, and is not given again.
- **A catch-up brings Drive in step item by item and leaves what people did there** (lessons 229 and 230):
  `drive_engine._catch_up` compares name, folder, sharing, look (`_LOOKS`), lock, content and comments. Whose a difference
  is, is never guessed from the copy's time: an edit shows in the file's versions (`account_in_use.copy_edited`; a rename, a
  share and a comment move the time and add no version), a share is Bitport's only with its own record of having given it
  (`_follow_shares`). So every write of Bitport's to a copy's content calls `account_in_use.content_written`, or it reads as
  a person's edit. Edited on both sides, the new Workspace's version stays and the file is named for a person; so is a new
  comment where somebody outside can open the copy (`COMMENTS_HELD`), for Google decides whom it emails. The repair after a
  check keeps to the same rule, one a person orders does not (`settings.unasked`). The mirror is another contract: there the
  source wins. After any change here, play more histories than the suite does: `HISTORIES=500 .venv/bin/python -m pytest
  tests/test_drive_histories.py -n 7`.
- **What somebody changed themselves in the new account is no fault of the migration** (lesson 326). One email they read, or one file
  they renamed, kept them at "Needs a look" for good, and every catch-up after it read as failed. `account_in_use.set_apart` takes
  such differences out of a service's findings, between the comparison and its verdict (`verify_sample.run`), into
  `result["theirs"]`. They are never hidden: the findings queue keeps each as a closed row with the reason `THEIRS`, the gate counts
  them, the page says how many. `_Judge` tells them in two ways. Of a Drive copy the ledger knows the name, folder and content that
  Bitport gave it. Everything else goes by elimination: the last whole check had it in order (the stamp `checked:<service>`, which
  `remember` writes), the old item has not changed since, Bitport has written nothing about it since, and somebody works there:
  they have signed in to the new account, whenever that was; the administrator since the first item came (lesson 328).
  What cannot be told stays a finding: an item changed in both accounts between two checks, what was wrong before anybody worked
  there, more than ten things and a tenth of everything deleted at once. So does what Bitport owes: an old link (`Seen.owed`), a guest's old
  address, access that ended in the old account and is still there (`_given`). What is gone from the new account leaves nothing to
  read, so no row of the check waits for it. A repair that a person orders puts back what is theirs too. Limits: a check that
  learns to compare something new must raise `verification_coverage.VERSION`, or what it finds first reads as theirs; what they
  changed before the first whole check, or around such a raise, stays a finding, a Drive copy's name, folder and content aside; so
  does something of their own that is called like a migrated thing (`duplicates`).
- **An item gets what it was shared with itself, never again what its folder gives** (lesson 252; it reverses 2 August's
  "every document carries its own share access"). Google folds a share that says what the folder's says into the folder's, so
  those writes left nothing behind but Bitport's record of having given them, and by that record a later, better share read
  as taken away by the person. So whatever compares shares compares *own* roles on both sides (`drive_engine._own_role`,
  from `permissionDetails`: only `permissions.list` fills it, the `permissions` of a listing never). Only a copy that waits
  outside its colleague's folder (`placement`) or an outsider's item has the folder's people itself, `STRAY_GRANTS_LIMIT`
  at most unless it stays outside for good. A record says something only while its share is there: one that the old side ended, or that Google folded, is
  forgotten (`db.forget_grants`), and one that both sides made is on record as `MADE_THERE`, never Bitport's to end.
- **A folder that only chosen people may open is closed before anybody or anything goes into its copy** (lesson 256; Google
  calls it limited access, the field is `inheritedPermissionsDisabled`). Google takes that by `files.update` alone and for
  folders alone: `_make_folder` makes, closes, and deletes again what Google would not close. `_limit` follows a later
  change by the mark `limited:<copy>`, which says that the old one was seen closed and who closed the copy; what somebody in
  the new Workspace opened or closed stays. Nothing more goes into a copy Google would not close (`_left_open`). A single
  *file* only Google itself closes, so its copy lies in a closed folder "Limited access" (`closed_file`, `_closed_folder`;
  mapping type `limited_folder`, under the id of the *new* folder it is in): whatever compares where a copy lies must allow
  for that. `permissions.list` names who merely *sees* a closed folder as a reader with `view: metadata`. They have no
  access, so ask for `view` and leave them out, as `pagination.every_permission` does.
- **What a person keeps in a colleague's folder is theirs, and no walk from their own My Drive reaches it** (lesson 254). So
  every Drive pass, a catch-up's too, also asks for all they own and takes what lies in no folder of theirs
  (`_sweep_owned_unreached`). Its copy lands at the top of their Drive and is noted once for the folder it belongs in (audit
  type `placement`, the folder in its message); `repair.place_unreached` puts it there after the pass (`main._after_drive`),
  when the colleague's own run has made that folder. It stays at the top while that folder is binned or not migrated, and
  for good, with a shortcut in its place, where its owner may not write (`SKIPPED_PARENT_READ_ONLY`; the shortcut is on
  record as `folder_shortcut`, and goes when it is needed no more). `id_mapping` holds the folder it was put in, so a move
  on either side shows. The check asks `Verifier.at_top` before it names a place.
- **That Google shows no folder does not mean that there is none** (lesson 299). An item's `parents` is empty for whoever may
  not open the folder it lies in: who was taken off a team's folder still owns their files in it, and an administrator's
  transfer leaves files so. `_hidden_folder` asks somebody whom the item's own shares name as let in from above. Whatever
  reads `parents`, on either side, takes an empty one for "not shown" and goes by `id_mapping.parent_target_id` instead.
- **What was handed to a colleague after it was migrated has one *current* copy** (lesson 295). Which copy an old item has is
  asked of `db.copies_of` (current ones first), `target_for_source_id` or `copy_for(person, ...)`, never of `id_mapping`
  directly. The first owner's goes on while they may still edit the old item and the folder it lies in (`_goes_on`): their
  run follows it (`_follow_handed_over`), the new owner may edit it (`shares_since`), whose record says
  `SKIPPED_WITH_A_COLLEAGUE`. Otherwise the new owner's run makes one of their own, and the first is outdated from then on
  (`SKIPPED_HANDED_OVER`): named in the client's report, compared with nothing, counted while it is there. Nothing of a
  shortcut can be changed, so its new owner gets their own and the first goes into the bin (`_bin_the_first`); one that
  still opens an outdated copy is made anew by the next catch-up, in a shared drive too (`_opens_an_outdated_copy`), or by
  the repair after the last one. Google's own hand-over of a copy is not used: it writes to the new owner. Left: who hands over and then leaves the company leaves their copy behind beside the new
  owner's; the mirror knows nothing of this; the count of a whole Workspace shows an outdated copy as one more. After any
  change here: `HISTORIES=2000 .venv/bin/python -m pytest tests/test_team_histories.py -n 8`.
- **A catch-up follows a shared drive as it follows anybody's** (lessons 248, 250, 251): its files go through the same
  `_catch_up`, and once one of its people has signed in to the new account, what was done in the new drive stays
  (`SharedDriveMigrator._worked_in`). Members go by Bitport's own record, one per drive and person (`shared_drive_member`,
  `<old drive>:<new address>`, "<role> on <name>"); the last manager and Bitport's own account are never touched. The name
  and each restriction have a mark of their own, under the *new* drive's id, for a reset clears records and leaves marks:
  kept as one mark, a drive closed later did not close. Google makes a drive open, takes no restriction with it and says for
  half a minute that it does not exist (`_change_drive` waits), so closing it comes before anybody is let in and any file
  lands. What the new Workspace closes by itself is not Bitport's to open. The ledger keeps a drive under whoever it was
  first migrated as (`_key`), for two signed-in people can be in one. Items in a shared drive have no `shared` and no
  `writersCanShare`: `hasAugmentedPermissions` says that one was shared itself (`_as_in_a_drive`).
- **A name, a place and a share follow in mail, calendars, contacts and to-do lists too** (lesson 235): a mark per thing
  (`db.setting_carried`, kept in `mirror_fingerprint` as `setting:<service>:...`) says what the old side said and what the
  copy showed when Bitport last wrote it. `account_in_use.follows` compares both: only what changed on the old side since
  is written, and only while the copy still shows what Bitport left there. The first look in an account somebody works in
  only notes how it is. Access is taken away only on Bitport's own record of having given it (audit rows `acl` and
  `calendar_acl`, message `role=...`), so nothing may delete those or write another text over them (lesson 240), and only
  when `people_left.ended_there` says that somebody ended it: a deleted old account is named on nothing there any more, and
  that is nobody's decision (lesson 246; anything new that takes access away must ask it). A label put
  on a contact, or a task moved, changes its time as an edit does: `kept_time` and `taken_along` keep Bitport's write from
  reading as the person's, and theirs from reading as Bitport's. After any change in these four engines: `HISTORIES=500
  .venv/bin/python -m pytest tests/test_other_histories.py -n 7` (`HISTORY=17` plays that one alone).
  The route without an administrator as a whole (sign-ins, lost licences, services and accounts, outages, power cuts, the domain
  switch): `HISTORY=100-159 .venv/bin/python -m pytest tests/test_adminless_histories.py -n 8` (about ten minutes). Known to fail
  there and put off: a share taken back on the day its colleague loses the account stays "needs a look" (155, 109), and a meeting
  that somebody left in the new account comes back when it is changed in the old one the same day (130).
- **A calendar comes over once, with its owner** (lesson 239): everybody who manages one sees it as their own (`accessRole`
  "owner"). `calendar_engine.own_calendar` says whose it is (Google's `dataOwner`, else the first to claim it); the others
  follow it (`sync_subscriptions`) and get their role with its sharing. An event put on another calendar is moved, never
  imported a second time (`_moved_here`, lesson 238). Repeating events (lessons 244 and 245): days go after their series, for
  Google promises no order; a cancelled day has no time of change, so `_version` says "cancelled"; Google leaves out what is
  empty or as usual, so `_patch_body` tells a copy what to drop (`_WHEN_LEFT_OUT`); a day whose series is not in the calendar
  is an event of its own. Left as it is: one changed day keeps the guests of its series, a file taken off an event stays on
  its copy, and a calendar handed to a colleague while both Workspaces are in use gets no further changes.
- **To-do lists are written from the last task to the first** (lesson 236): Google puts a task made without `previous` at the
  top (126 of 126 pairs on dharan), and only `position` says where one stands. A listing leaves out a task assigned from a
  Doc or a Chat space unless `tasks_engine.SHOWN` asks. The old account's own first list (`@default`) goes into the new
  account's own (`_into_main_list`, lesson 237).
- **Without an administrator of the old Workspace (`source_auth == "user"`) nothing may ask that administrator anything, and
  nothing may take one signed-in person's view for the whole** (lessons 271 to 274). Whose a shared drive is, is asked of
  `shared_drives.ours(auth, db, settings)`, never of the last count's table, and the old drives are gone through with `for m
  in shared_drives.migrators(...): for d in m.list_source_drives(True)`, each drive once, on both routes. What Google does not
  answer there decides nothing (lesson 306): a drive stands in `ours` with nobody to ask, its files are nobody's until the next
  run (`undecided`), and the verdict says so. Only `PermanentAPIError` is a "no" of Google's; `RuntimeError` is no answer.
  Whether a sign-in
  works is asked through `user_signin.tried`; one Google refuses for good is set aside as `<address>.refused`, so
  `oauth_store.signed_in` leaves its owner out everywhere at once; Google not answering is no refusal. Who has to sign in
  again is said by `oversight.watch_signins`, an account that is gone by `people_left`. Who else works there is asked of
  `user_signin.everybody`: no answer means not known, never nobody (lesson 287). What the verdict covers there is
  `parity_gate.judged`. No import by Google ends a run there, so the run brings the full check and its verdict itself: the
  follow-on `tally-check` after a run of everything, `verify-after-dms` after a catch-up (lesson 275), and nothing may wait for
  an import or offer one (`api_server._adminless`). Before the first client on this route, and after any change to it: `pytest
  tests/test_adminless_rehearsal.py` plays a whole migration through Bitport's own API, jobs, follow-ups and watchers, from an empty one
  and the new administrator's sign-in on, and the weeks after it: somebody signs in late, ends their sign-in, loses their account, no licence is free, the end.
- **What waits for a person has one way to Home** (lesson 276): a problem written for whoever runs the migration is listed by
  `run_watch.waiting_for_a_person` and stands under "Needs you" there and on the Simple page; the others are the job
  monitor's. `status_view`'s headline is also on the client's own page, so it never holds a name, an address or a domain. What
  the verdict finds by itself is named in `known_issues.GATE`. A run refused by `readiness.gate` never began: it is no crash,
  and what would have followed it is not owed (`run_watch.not_ready`, lesson 279).
- **A person's pause of automatic repairs ends with a person's word only** (`api_server._paused_by_a_person`, lesson 288). Every
  other pause is Bitport's own, after a stopped run or check, and the next full check ends it.
- **A comment is written before its file is shared**, or Google would email everybody who can see the file about it: so on a first
  run a colleague's comment is the owner's, naming its author, and only a catch-up posts one as its author.
- **What people outside share is gone through at every run** (`drive_engine._external_access`, lesson 281), for access can be
  given and copies have to follow their owner's edits; what Google refused is asked for once a day, not every half hour.
- **Every run looks who has left before it writes anything** (`people_left.look`, lessons 226 and 227): somebody whose
  account is switched off, archived or deleted, on either side, gets `identity_map.entity_type` 'left' instead of 'user',
  so every loop over a migration's people skips them; `notes` say why, one problem is opened, and the next whole run after
  the account is back takes them up again, looking back to when it stopped reading them. A loop that must still know them
  (managers, the User map, reports) asks for both kinds. Accounts are known by their permanent Google id (`account_ids`):
  that tells another address, which the ledger follows, from a deletion, and a restored account from a new one that got
  its address. Only the Directory is believed, never the error a service gives for such an account. That a new account
  existed is read from what lies in it, never from a shared drive's records, which stand under whoever the drive was read as
  (`_arrived`, lesson 303). Everybody gone from the old Workspace at once is taken for a mistake and tried as ever, except
  who lost their sign-in or their new account: trying would make that account again, empty, where the real one could still
  come back (lesson 304).
- **Whose new account has no licence waits for it** (`people_left.no_licence`, lesson 313): Google refuses them Drive, email and
  calendar, and its list of licences names others but not them. From then on they are 'left', every run tries to give them one
  (`main._license_run_accounts`), and the run that succeeds goes on with them at once. The page counts them as still to be
  migrated. A licence that is taken away after their email came is never given back by Bitport. A list that names nobody means
  not known: some editions are sold another way.
- **What an account of the OLD Workspace does not have is neither a failure nor a licence missing in the new one** (lessons 315, 316
  and 325). Who is refused a service is asked on the old side first, with one light question (`verification_reads.off_there`);
  `config.NO_SERVICE` then stands under (person, person, service), and `db.not_there(conn)` tells every other part who lacks
  what, and whether any of it was migrated before. Never had: nothing to migrate or compare, and it counts as done. Lost
  after it was migrated: the last check stands. Lost half way: "Not finished", without holding back their email. Whatever
  the last run was told already is asked once, not for a minute; once it is there again it is read whole. In the middle of
  a run an engine stops asking for that person after one used-up series of tries and the light question
  (`verification_reads.until_gone`), and what was merely not reached yet is no failure (`db.let_go`). Nobody without a mailbox holds
  Google's import, the email counts or the list before the switch. It is said once after each pass
  (`people_left.say_what_is_not_there`), and when nobody has it any more the notice and the headline name what it mostly
  is: a subscription that has ended. The new side is another matter: a new account may need minutes, so it keeps every try.
  What Google still gives out goes on being migrated, on both routes: a subscription ends one service after the other, and email can
  go on for hours after the calendar (infinexcreation.com, 2 Jan 2027). So an old administrator who lacks a service is no reason to
  refuse a run: others of the old Workspace are asked (`readiness._anybody`), and nobody having it is a row with `none`, said and gone
  past. Only a Start is refused, and only where Drive, email and calendar are all gone (`start_checks.check_ready`). What ends between a
  run and its check keeps its last verdict (`verify_sample.run`). The new Workspace, and a seed, need every service as before.
- **Every link opens the copy, also when its file comes later** (lessons 317 to 320): somebody signs in after the start, or Google
  refused the file that day. An email notes the files it names that have no copy yet (`link_pending`), also while nobody has
  any, and is replaced after the files of whichever later run brings them (`repair.relink_pending_mail`, called by
  `main._after_drive`); what its reader did with it has the last word. To-do lists are read through the links in every run.
  Meetings, comments and what Docs, Sheets and Slides link to are named by the check and put right by the repair after
  it, also where somebody already works in the new account: those links are Bitport's own debt, and nothing else of theirs is
  touched (`account_in_use.only_never_arrived`). Whoever looks for a file's id in an email looks in `verify_sample.mail_text`: a
  base64 body, every email in Nepali, hides it. Only split mode still holds such an email back until its file is there.
- **Only Google's own no is a no** (lessons 306, 309, 310 and 314). The number of an answer is asked of
  `verification_reads.status_of`: "slow down" is 429, also where Google says it with a 403 and every try was used up. No answer
  (`RuntimeError`) decides nothing, and the next run asks again. A comment that is plainly refused wrote nothing, so the next
  way is tried at once; after a lost answer it is looked for again, and written ten minutes later if it is not there.
  Whether a colleague is still in the old Workspace is asked of their sign-in, never of a service they may lack (lesson 322).
- **There is a line about somebody while something of theirs is being migrated, and no longer** (`progress.at_work`, lesson 311). A
  count from anything else, a repair or a later try, is ignored: it had opened a line nobody closed, and "no progress" followed.
- **A Message-ID can sit far down a long header block** (dharan: bytes 8,818 and 11,426):
  `gmail_engine._message_id_header` reads to the blank line that ends the headers, never a
  fixed window -- an 8 KB one read them as missing, and a body line as a header. An email without one goes the way of every other
  email; whether it arrived already is told by all that is in it (`mail_identity.landed`, lesson 312).
  Two that are the same to the letter go one after the other (`mail_identity.alike`, lesson 324): side by side the one took the
  copy the other had brought a moment before.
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
unknown, or a service nobody in the old Workspace has any more, is logged and the run goes on). Tests set `BITPORT_READINESS_GATE=0`.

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

**The seeder's tests share one set-up with the rest.** `data-generator/conftest.py` takes its
fixtures from `tests/conftest.py`. As a copy it fell behind twice, and one test then sat in real waits
for minutes at ~0% CPU; run apart, its tests stayed broken for a day unseen (lesson 262). So a plain
`pytest` runs both folders. A test that seems stuck: `pytest -o faulthandler_timeout=45` shows where it
waits; reach for that before guessing.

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
naming `chat` or setting `MIGRATE_CHAT=true` still turns it on. So no start screen may tick it by itself (three did until
lesson 218: the Jobs page, the quick check and the saved run switches, which no longer restore a Chat tick). The client is
asked in the message from Get started, and `client_report` / `client_update` name it under "Left in the old account"
when no space was migrated. Its findings are Chat API limits
(DM becomes a group chat, a bot cannot post or join -- `known_issues` chat.*). A run mints ONE token for every
scope and one ungranted scope fails every call, so: the launch probes each pass's extra
scopes and writes it on or off (`plan`, named in the launch detail); the run's own gate
(`main._gate_on_delegation`) tries scope_guard's unattended re-grant first and otherwise
switches off only the ungranted passes (`drop_ungranted`, exported to child processes via
`SCOPE_DROPPED`, which `_enable_selected_services` honours); and every other process's
`AuthManager` does the same check once before its first credential, in its own settings
only (never os.environ in the shared API process). There is no switch in the UI to
migrate less. Groups (before Drive) and rooms (before Calendar) are created
by the run itself (`main._before_passes`). A catch-up brings those added since, members too, once a day and always when it
is the last one after a domain switch (`main._groups_due`); it puts back nothing the new Workspace removed and takes nobody
out of a group, which the list before a switch names instead (`cutover.groups`, lesson 224). Calendar subscriptions are re-followed after
the last pass. `verify_scopes.every_toggle_scopes` must list every flag, or no wizard
grant ever includes its scope.

**One-to-one details now carried**: Drive `createdTime`, star, folder colour, custom
properties, download ban, "writers can share" (in the create/move call, with a retry
without them if Drive refuses -- `with_carried_fallback`) and a lock (applied last), all of which the one-to-one check
compares (`drive_engine.lost_settings`, lesson 263: what the old item has and its copy has not; what only the copy has is
somebody's own) -- `test_drive_histories.test_the_check_names_every_change` changes one thing at a time on the copies and asks
whether the check names it, so a new setting to carry goes into `seen` there. Mail, calendars, contacts and to-do lists have
the same test (`test_other_histories.test_the_check_names_every_change_and_the_repair_undoes_it`, lesson 265), which also asks
that the finding has a name in `known_issues` and that one repair puts it back, unless it is a person's to decide (`STAYS`):
a new field to carry goes into an operation and the `judge_*` of its service there;
calendar guest permissions, `source`, typed out-of-office/focus/working-location events,
calendar-list colour/name/reminders/hidden/shown, a new Meet link for a future meeting on its
organizer's copy; exact Gmail threads (`threadId`, one conversation at a time); Chat
`createTime` in import mode (falls back to "now" if refused), threads, reactions, DMs and
group chats, and a shared space migrated once (`db.claim`, the `tenant_claims` table);
contact photos, and every field of a contact the People API writes (`contacts_engine.ALSO`, lesson 266). The per-user tally compares every mapped Drive item and reads `DIFFERS`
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
and gcloud. Approval also takes the target admin off each migrated shared drive it holds only because it
created it (Google makes a drive's creator its organizer; `shared_drives.release_copying_admin`, lesson 116): its
source role is put back where its own source account was a member, and it stays where it would leave no organizer.
**From approval on both Workspaces are read-only, the new one too** (operator, 31 Dec 2026, dharan.gov.np; lesson 247):
`domain_guard.finished` answers for a migration or a domain, `auth`'s transport guard refuses every request that is not a
read (no client skips it), `job_admission` every job but those in `AFTER_APPROVAL`, and the mirror ends. *Undo approval*
is the only way back: it stops the clock and makes the admin each drive's organizer again (`rejoin_copying_admin`), since a re-run grants and
copies into the drives as the admin. It never acts while one of the account's jobs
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
show); `pass_unexplained` closes like `failing` -- none of its failures is left in the ledger -- and `pass_retry_stalled` once
nothing of what it had gone on trying is (lesson 305); and an older incident of one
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
Google then adds a "Form Responses" tab of the Form's own to the Sheet, which the check names
(`drive.form_relinked`). Only those tabs are accepted, one for each Form Google says is linked
(`form_relink.linked_forms`, which records a link made by hand too); the rest is compared and repaired
as any Sheet (`native_repair.without_form_tabs`). A catch-up never imports a newer old Sheet over such
a copy: that would replace the tab the new Form's answers land in, and an old Form that is still
answered changes the old Sheet with every answer. It writes the old tabs in place, in one batch
(`native_repair.carry_into_linked_sheet`, lesson 219).

**A domain switch, who does what (lessons 80, 81, 140, 206-208).** Google lets one Workspace have a domain, changes
nobody's address by itself, and can take up to seven days between the old Workspace letting go and the new one getting it,
so Bitport sees two halves with a gap. `domain_rename.watch` (every sweep) finds a half by the admin's address or permanent
id and records it; `auto_step` applies it once everyone in the migration has their new address there (`side_state`:
"moving" until then), rewriting the ledger, the config and the kept sign-ins, and owes one last catch-up. `cutover.py` is
the page's list before, between and after. `switch_addresses.py` notes daily who has which address on the domain while the
old Workspace still has it, and on the operator's click gives them in the new one, the admin last. Until a person or group
has their new address, `domain_guard.former_address` keeps `user_profiles` and `groups_engine` from making a second one.
Anything that holds an address across the switch must ask `domain_guard.address_today`. Half way through, the temporary
addresses of the old accounts stand in `colleague_map` (`people_left._follow`, noted at the start of each run), or a share
there would name an outsider; `domain_rename._rewrite` drops those rows before it writes the switch (lesson 246).
Without an administrator in the old Workspace the sign-ins say what it is called now (`user_signin.tried` gives each one's
address of today; `domain_rename._watch_signins`, lesson 283). When nobody's works and the new side has the domain, the old one
goes by Bitport's own `old.<domain>`, no last catch-up is owed (`user_signin.over`), and a check that can read nobody is refused
(`user_signin.nobody`), so the last verdict stands. Nothing may tell such a client's operator to sign in there as an administrator.
Google itself goes on naming people by the address they had before, on old shares and in old events (lesson 284): an address it
gives for the new side is compared only after `domain_guard.since_switch(address, "target")` (shares and members through
`pagination.as_called_now`, calendar rules through `calendar_engine.whom`), one of the old side always goes through
`db.resolve_identity`. And it deletes every site built on a domain with that domain: `cutover.by_hand` names them first (286).

**A person's mail can go to its own account (User map, 22 Dec 2026).** `identity_map` stays one target per
person and means "Drive and everything else" (sharing, calendar, contacts, tasks); `mail_target_map` moves
mail only. Every mail reader asks `db.mail_account(db, person, default)` (safe on a stand-in ledger): the run's
mail pass and mail settings (`main.migrate_user`), the mailbox completion check, Google's import map
(`dms_migrate.ledger_identities`), import progress, `verify_sample.Verifier`, `verify.py`, tally,
dms_user_verify, mail_dead_links, dms_link_rewrite, dms_label_alignment and trash_duplicates. A tool not on that
list still knows one target, so `GmailMigrator` refuses a split person's mail into any other mailbox by name, and
reset_target, wipe_target, wipe_dms_mail and undo_migration refuse split people (`db.split_refusal`).
The User map refuses to re-point anyone already migrated: the ledger maps their items into the old account,
so the next run would skip them -- unless that account was deleted (`people_left.lost_account`): then the records go and
they start afresh. It also lists, without a wire, who is in the old Workspace but not in the migration
(`switch_addresses.left_out`, from the daily look); someone new there opens a problem the same day (lesson 222).

Open work and the handoff to Codex: `docs/CODEX_HANDOFF.md`.
