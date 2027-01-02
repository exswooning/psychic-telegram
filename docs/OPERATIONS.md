# Operations: boxes, deploys, dharan's Mirror, the campaign

What a fresh session needs to operate Bitport today, and what is not in the code. Code: [CODEMAP.md](CODEMAP.md)
(every module, generated) and [CODE_GUIDE.md](CODE_GUIDE.md) (the why). State and history: the State section of
[tasks/synthetic-10-plan.md](tasks/synthetic-10-plan.md). Last updated 29 Nov 2026.

## The boxes

| box | reach | what runs there |
|---|---|---|
| Mac VM (Lima `fableplan2`) | `ssh -F /Users/aryan/Documents/Codex/fp2-vm/fableplan2/ssh.config lima-fableplan2 sudo bash -s` | account 3 = a. -> b. campaign (fableplan2): reruns, scenario units `fp2-*`. 2.9 GB RAM, no swap. Runs on the Mac's network: when the Mac drops, so does the VM. |
| l3novo (Tailscale 100.79.158.38, LAN 192.168.1.9) | `ssh -i ~/.ssh/bitport_lenovo root@100.79.158.38` | account 7 = dharan.gov.np -> new.mdharan.com (Drive-only Mirror, cron); account 5 = a. -> b. 300-user seed (`bitport-seed300-56b`, systemd-run, MemoryMax 15G). 8 cores, 19 GB. |
| asuswb (Tailscale 100.93.130.93) | `ssh root@100.93.130.93` | idle; shares l3novo's public IP. |

Times on the boxes and in logs are UTC; report to the operator in Nepal time (UTC+5:45).

## Deploying

- **VM**: `~/bin/fp2_install_when_idle.sh TAG LIST` (wraps `~/bin/install_vm.sh`: hash-checked copy to `/opt/bitport`,
  rollback in `rollback/fp2-TAG`, restarts bitport-api + webui; refuses while any job is active or queued, retries
  each minute). A running campaign process keeps the code it loaded; a fix reaches the next scenario process.
- **l3novo**: only with the operator's word for that deploy, between runs (dharan's Mirror cycle is at :05 and takes
  under 3 minutes after the first). The box's files are NOT HEAD: each is some older commit plus earlier patches.
  Never copy the repo's file over it. Apply only the approved commit: `scp` the box's file down,
  `git diff C~1 C -- file | patch -p1`, hash-check, `py_compile` under the box's venv, keep the old file in
  `rollback/l3-<tag>/`, copy in. Restart `bitport-api` only when api_server.py (or what it imports) changed.
  All of that is `scripts/ops/deploy_patch.sh BASE "files" ["units"]` (26 Dec 2026): it refuses while a job is active
  (exit 2) or when a box file is not BASE's version (exit 3), and writes the deploys.jsonl line. Never hand-type the
  idle check: piped into grep, its refusal was lost (lesson 121).
- **The web page**: commit, then `scripts/ops/deploy_web.sh`. It builds, keeps the page it replaces in `/root/rollback-<time>/dist`,
  copies without deleting old chunks (open tabs keep working), checks what `/app/` serves and logs it; it restarts nothing and
  refuses while a job is active. **Going back:** `scripts/ops/deploy_web.sh --back` puts back the page the last deploy replaced;
  `VITE_WORKSPACE_UI=0 scripts/ops/deploy_web.sh` builds the interface from before 28 Dec 2026. `/next/` is a November copy
  of the new one, out of date.
- A process check that greps for script names must not match its own command line: use
  `ps -eo args | grep -E "^[^ ]*python[^ ]* .*main[.]py ..."`, not `pgrep -f` over a heredoc that names the files.

## A client without an administrator

Each person signs in once through a public link; how it works and what stays behind: [tasks/adminless-route.md](tasks/adminless-route.md).
The operator's steps are on Get started. What the box needs: a public address (Tailscale Funnel, for `/api/v2/signin` and
`/api/v2/client-status` only) and `BITPORT_CLIENT_ORIGIN` set to it. The sign-in file must hold that address with
`/api/v2/signin/callback`, and Google gives a file only once: **if the box's public address changes, every client's file has to be made
again.** The sign-ins are in `keys/<account>/user-tokens/`; the file, `user-oauth-client.json`, is what makes an account adminless.

## dharan.gov.np -> new.mdharan.com (account 7)

- **READ-ONLY since 31 Dec 2026 (operator: "dont run anything delta on it make a read only access no modifications",
  "no modifications on the new side either")**: finished and approved 25 Dec, `dharan.gov.np` is the new Workspace now and
  people work in it. Bitport refuses every change on both sides (lesson 247). Read it only when the operator asks; it is
  not test data. Bitport's access goes on 24 Jan 2027. What follows is history.
- **PAUSED 30 Nov 2026 (operator: "kill delta on dharan")**: the Mirror cron is commented out on l3novo (backup in
  `rollback/l3-mirror-paused-30nov/crontab.before`); nothing reads dharan. Its source was renamed to old.mdharan.com
  (#389), so before turning it back on, account 7's source domain and admin must be updated.
- **What carries changes**: since 29 Nov 2026 11:25Z, the Mirror, Drive only, deletions held:
  `5 * * * * cd /opt/bitport && MIRROR_SERVICES=drive .venv/bin/python main.py --account-id 7 mirror >> logs/7/mirror.log 2>&1`
  (the old hourly delta's crontab is in `rollback/l3-mirror-6a56e0d/crontab.before`). Mirror settings: enabled=False
  (cron drives it, not the API scheduler), deletion_mode mirror, deletions_paused=True, users None.
- **Why the Mirror**: the delta carries new files and edits only; it never renames, moves or trashes a copied file
  (measured 29 Nov: ward11 trashed 802 items on dharan, all still live on the target). The Mirror carries new, edit,
  rename, move, sharing and trash (live test on a. -> b., 11/11: `scripts/ops/mirror_live_test.py`).
- **Mail is never mirrored for dharan**: `MIRROR_SERVICES=drive`. Its mail goes by Google's DMS; a Mirror would send
  mail through the engine (the split-mail rule forbids bulk mail by the engine).
- **Held deletions**: a cycle's proposal is only a reading. The first cycle proposed 60 of it.department's files that
  were LIVE on dharan (a misread 404). Before approving, check each one on dharan
  (`scripts/ops/mirror_held_check.py`). Approve with `mirror.apply_deletion` per row (it re-reads dharan and refuses a
  live file since df8154f) -- not `main.py mirror --decide apply`, which also turns the holds off. Deletions only ever
  go to the target's bin (recoverable), never a permanent delete.
- **Checks**: `scripts/ops/dharan_delta_confirm.py SINCE` (every file created/edited on dharan since SINCE, side by
  side: name, folder, time, content by md5 or export); `dharan_reflect.py` (whole-Drive compare: renames, moves,
  missing, gone); `dharan_modifications.py` (trash and sharing). All read-only on dharan.
- Nothing on dharan is ever written. Its source guard reads changes by Bitport/tools/Google as 0.

## The campaign (VM, account 3)

- Scenario families: `err:*` (each known issue seeded, then fixed), `fail:F-*` (20 faults injected into a real run:
  `campaign_failures.ROWS`), benchmarks, watchers. Results: `logs/campaigns/fp2-vm-<name>/results.jsonl`.
- **F family status (29 Nov 21:30 NPT)**: PASS F-kill, F-kill-random, F-stop, F-memory, F-reboot (1 Dec), F-tamper, F-api, F-net-3, F-net-12, F-lost,
  F-webui, F-source-delete, F-source-edit. In reruns3: F-rate, F-suspend, F-tamper, F-double. Re-run after:
  F-api, F-disk. Need the operator: F-dms-held (target admin login in `/etc/bitport/dwd.env`), F-scope (an Admin
  console login for the DWD re-grant). Not run yet: F-reboot (after the seed), F-deploy (its own slot).
- A scenario failing on the box's network is UNVERIFIED, never FAIL (33957fa); a failed step still undoes its
  drop-in and tmpfs (d650345). Reports judge only a run's chosen users (30f2b05) and skip speed under 1,000 items
  (984d07f), so one-twin scenario runs no longer raise false verdict_fail incidents.

## Daily copy limit: the batch schedule

**Batches only when Google's limit shows (7 Dec 2026):** you do not need to plan. A plain run goes on as one run; if refused copies
pile up across the tenant (40 in 90 s from 3+ users), Bitport stops it, plans batches for the users not DONE, sleeps and runs them.
`CAP_AUTO=0` turns that off. A manual plan below still works.
While it sleeps it also rewrites DMS-delivered link mail whose files have all landed (`link_rewrite` sleep work, `dms_link_rewrite.py
--complete-only`); mail with a file still missing waits for the final pass.

`cap_schedule.py` (in the product since 6 Dec 2026; replaces the box-only script `/root/drive-batches/driver.py`, kept there
disabled). Plan: `POST /api/v2/cap-schedule {"action":"plan","account_id":N,"reason":"...","daily_gb":700,"user_workers":48}`
(users default to everyone not DONE); `GET /api/v2/cap-schedule?account_id=N` to read it; `pause`, `resume`, `clear`. It waits
for the allowance if the last 24 h already used it. Env: `CAP_DAILY_GB`, `CAP_STORM_FAILS`, `CAP_SCHEDULE_SEC`. Not a replacement
for the final full run: leftovers (users not DONE after five tries) are named in each batch's note.
Plan with `"sleep_services": ["contacts","tasks"]` to use each sleep for work that copies no Drive data. Deploy while it runs:
`WAIT_FOR_GAP=240 ./sync_vps.sh root@box /opt/bitport ~/.ssh/key` waits up to 240 min for the box to go idle, holding new batches
meanwhile (`GAP_MAX_SEC` for seconds); it still refuses if no gap comes. Commands: `scripts/ops/make_admin.py [--reset EMAIL]`,
`scripts/ops/speed_check.py [--account-id N]`, `scripts/ops/limit_probe.py --account-id N` (run at a cap stop).

## Google limits measured here

- **Daily copy cap, a. -> b. (corrected 6 Dec 2026)**: a SHARED limit of roughly 1.1-1.4 TB per rolling 24 h across all users -- not Google's documented 750 GB per user (at 11 cap stops each refused user had copied only 5-40 GB; all together 1,100-1,390 GB; `/root/dms-failures/capwho2.py`). Probed 6 Dec 2026 at a cap stop: it is on COPIES made on a. (an a. user's in-a. copy refused; a b. user's upload and in-b. copy, and an a. user's upload, accepted), so a download-and-upload route into b. is not under it (the box's Drive download, about 1.3 MB/s, limits that route; `/root/dms-failures/cap_probe.py`). Earlier reading: about 750 GB a day for the whole tenant, not per user (every user refused at once,
  a key from another project refused too; a. went from 6.1 GB on 26 Nov to 2,121 GB on 29 Nov 15:00Z). Refusal:
  `403 userRateLimitExceeded "User rate limit exceeded."`, rolling 24 h. The seeder carries Drive as "owed" and, after
  one refusal, skips Drive for an hour (6f21e66); a second pass fills it. Plan the 300-user run's copy days on it.
- **Google Sites** (new Sites): `files.copy` server-side DID copy a Site file (handwork-verify2, c01, 29 Nov). The test
  Sites were empty, so whether a Site's pages come across is unproven; CODE_GUIDE/CLAUDE.md still call Sites uncopyable.

## Watching

`scripts/ops/look.py`: one migration at a glance (runs, open problems, a line per person, the newest log's errors), from Bitport's own
records; the command is at its top.

`scripts/ops/status_all.sh`: one read-only call, ~20 lines, for everything (VM campaign, seed, dharan Mirror,
held deletions, latest incidents). Use it for a steward check instead of a dozen probes.

`scripts/ops/watch_boxes.sh` (run in the background) exits on the first change on either box: a campaign result, a
unit, an incident, a seed failure that is not the daily cap, seed RSS over 13.5 GB, a delta failing or over 30 min,
a box unreachable 10 minutes. Restart it after handling what it reported. Edit the seed unit name in it when the seed
is restarted under a new unit.

`scripts/box_heartbeat.py`: from OUTSIDE the box (the Mac via launchd, or any VPS via cron, every 5 min), says once when
the box has not answered for 15 min and once when it is back (lesson 85: l3novo was gone two days unnoticed). Default
check: the box's SSH over Tailscale. Set `INCIDENT_NTFY_TOPIC` for a phone push; on a Mac with none, a notification.

## Per-account console logins (Google's import)

The import signs in to the target's Admin console. Each account's own logins go in `/etc/bitport/accounts/<id>.env`
(root, mode 600; `DWD_EMAIL=`, `DWD_PASSWORD_TARGET=`, and `DWD_EMAIL_SOURCE=`/`DWD_PASSWORD_SOURCE=` when the source
needs one), read before the shared `/etc/bitport/dwd.env` (lesson 8). With it, a migration page's "Run delta" with
"then Google's import" ticked runs the whole client catch-up: Delta, then the import, whose count check copies a small
gap (lesson 83). "Catch up once" on the Migrate tab is the same for everyone, back to the last run that read
everything, now or at a set time (`run_at` on `POST /api/v2/migrate/delta`; lesson 197). A start due while a job of
the same client runs waits for it; one missed because the API was down is not made up.

Box work by hand that needs an account's job slot: `scripts/ops/held_slot.held(account_id, name)` holds it under the
script's own pid and releases it however the script ends (lesson 87).

## Tuning without a restart

`/etc/bitport/tuning.env` (root, `KEY=value` lines) is read at every job launch, by the API and the dashboard alike,
and laid over that job's environment (lesson 4): set `VERIFY_WORKERS`, `DMS_RECONCILE_WORKERS`,
`BITPORT_MAX_CONCURRENT_JOBS`-style knobs there and the next job uses them, with no API restart during a run. Its
values win over the units' own; delete a line to go back.
