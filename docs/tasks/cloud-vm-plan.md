# Past Google's daily copy limit: cloud VM plan, in phases (7 Dec 2026)

## The limit, as measured

- About 1.1–1.4 TB a day, shared by every user of the source tenant (a.), rolling 24 hours, refused as
  `403 userRateLimitExceeded`.
- Probed 6 Dec at a cap stop: it counts **copies made on the source**. Uploads into b. and copies made by b. users
  were accepted while a. was refused.
- a. -> b. has ~408 GB left (7 Dec 10:20 am NPT) and should finish inside today's allowance. These phases are for
  the next big copy day: the final full run's leftovers, the delta, and dharan into new.mdharan.com.

## The three routes

| | Route | Gain | Works for a protected / government source? | Cost |
|---|---|---|---|---|
| 1 | **Upload through a fast cloud VM** (download from the source, upload to the target; uploads are not counted) | Bounded by the VM's line: Hetzner measured 21 MiB/s, about 1.7 TB/day; a GCP VM next to Google, expected more (to be measured) | Yes: read-only on the source | VM hours; GCP traffic to Google APIs expected free (check) |
| 2 | **Copies made by the target user** (a short-lived read share of the source file to its target user, the copy made as b.) | Expected about 2x: b.'s own allowance on top of a.'s | **No**: it writes a share on the source. Declared sandboxes only (a.), never dharan | Source writes; the source guard must be re-baselined |
| 3 | **Spend the copy allowance on small files**: files above a size go by route 1, the rest by server-side copy | More files per day from the same allowance | Yes | None; only worth it once route 1 is fast |

## Operator decisions (7 Dec 2026)

- GCP, the free **e2-micro** (Always Free: us-central1, Standard network tier, 30 GB standard disk), under the Google account
  info@c.anupam-poudel.com.np. That account had no billing account on 7 Dec: the operator creates one (a card; the free tier
  stays free within its limits) before the VM can be made. A $1 budget alert goes on it.
- Keys on the VM: **a./b. only** for now. dharan's stay on l3novo until the operator decides.
- F-scope runs from the VM, still only after the final full run and gate.
- Google lists data transfer to Google Drive as "No charge" and the free tier says its external IP is not charged; checked
  against the billing report after the first day.

## Phase 1: code, no money, no writes to any tenant (done 7 Dec 2026)

1. **Relay** (`drive_relay.py`, unit `systemd/bitport-relay.service`, VM only): a small service on the VM, reachable only over Tailscale with a token. l3novo sends it one
   file at a time: source user, file id, target user, target parent, name, times. It streams the bytes through
   (`DriveMigrator._upload_streamed`, 64 MiB at a time, nothing on disk) and returns the new file id. The ledger stays on
   l3novo, and the VM holds no state, so it can be thrown away any time.
2. **Routing** (`drive_engine`): when a copy is refused for the daily limit, or a file is above `RELAY_ABOVE_BYTES` while
   a relay is up, send it to the relay; otherwise copy server-side. Done: with `DRIVE_RELAY_URL` set, every binary the
   download-and-upload fallback carries goes through the relay (`_sync_binary`), and `RELAY_ABOVE_BYTES` sends large files
   there before any copy (`_sync_server_side`). Unset, nothing changes. Throughput is measured on the VM, not assumed.
3. **Probe for route 2** (`scripts/ops/limit_probe.py --pull`, done): during a cap sleep, share one 200 MB a. test file with its b. user, copy
   it as b., read the answer, then delete and unshare in `finally` and re-baseline the source guard. Refused on any
   protected or government source.
4. Tests for each piece, then the full suite, gate and deploy in an idle gap.

## Phase 2: the VM (needs the operator's decisions below)

1. Create the VM (GCP e2-micro, us-central1, Standard tier, 30 GB standard disk; project `bitport-relay`), join Tailscale, install
   Bitport's relay only (`install.sh --relay`), with no web UI and no ledger.
2. Keys: the account's source key (the migrate key, read scopes plus the server-side copy scope) and target key, in
   `/etc/bitport/` mode 600. Removed and the VM deleted at teardown.
3. Measure: one 1 GB file through the relay, and then 50 GB; note MB/s and whether Google refuses anything.
4. **F-scope on the VM** (operator, 7 Dec): a Bitport install there with Chrome and the Admin login, run AFTER the final full
   run and gate. Its timing does not change: delegation is per tenant, so removing a scope still affects every box's run.
   F-disk stays on l3novo, also after the run.

## Phase 3: turn routes on

1. Route 1 + 3 on for the final full run and the delta, if Phase 2 measured more than ~20 MB/s.
2. Route 2 only if the probe shows b.'s copy accepted while a. is refused, and only for a. -> b. (a declared sandbox).
3. dharan into new.mdharan.com: route 1 + 3 only.

## Decisions needed from the operator

- Provider and billing: a GCP project with billing (which account), or Hetzner. A cost cap.
- Putting the delegated keys on a cloud VM (until now no key has left l3novo). For dharan, where a government source's
  files may pass through (the VM's region).
- The VM's lifetime: delete after dharan's run, or after the a. -> b. sign-off.
