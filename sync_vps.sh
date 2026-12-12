#!/usr/bin/env bash
# sync_vps.sh
# ===========
# Push the current working tree to an existing deployment and RESTART its UI.
#
# The restart is the point. An rsync alone updates the files while the running
# server keeps serving the page it already has in memory -- so the browser
# shows old code and every "I deployed the fix" is wrong. That happened: a
# render fix was rsynced to the VPS, the process was left running, and the bug
# appeared entirely unfixed through the tunnel.
#
#   ./sync_vps.sh root@203.0.113.10 /root/workspace-migrator [ssh-key] [port]

# WHAT A DEPLOY RESTARTS DEPENDS ON WHAT IT CHANGES.
#
# Restarting bitport-webui kills a seed or reset that webui launched (its Job
# launcher does not start a new session), so a restart is never free -- and a
# purely cosmetic change to the frontend used to cost exactly the same as a
# backend one. The dry run below lists what this deploy would change on the box;
# when none of it can alter what a running process does (the frontend, which is
# read from disk on every request, plus tests and docs) NOTHING is restarted and
# no job is touched. Anything else restarts, as before, and says which files
# made it so. FORCE_RESTART=1 restarts regardless.
#
#   printf 'migration-webui/src/x.tsx\n' | ./sync_vps.sh --classify   # -> frontend-only

set -uo pipefail

# The paths that cannot change what a running process does.
runtime_changes() {
  local p
  while IFS= read -r p; do
    [[ -z "$p" || "$p" == */ ]] && continue
    case "$p" in
      migration-webui/*|tests/*|data-generator/test_*|data-generator/conftest.py|*.md|.gitignore|DEPLOYED_COMMIT) ;;
      *) printf '%s\n' "$p" ;;
    esac
  done
}
# Render the installed deployment directory into service templates. Never assume
# the old VPS location applies to a laptop installation.
render_unit() {
  python3 -c 'import re,sys
port=sys.argv[2]
if not re.fullmatch(r"[0-9]{1,5}",port) or not 1<=int(port)<=65535:
    raise SystemExit("Invalid installed web UI port")
unit=sys.stdin.read().replace("/root/migration",sys.argv[1])
unit=unit.replace("webui.py --port 8080","webui.py --port "+port)
unit=unit.replace("webui.py, port 8080","webui.py, port "+port)
print(unit,end="")' "$1" "${2:-8080}"
}
if [[ "${1:-}" == "--render-unit" ]]; then
  render_unit "${2:?missing deployment directory}" "${3:-8080}"
  exit $?
fi
webui_port() {
  python3 -c 'import re,sys
ports=re.findall(r"(?:^|[/\s])webui\.py\s+--port\s+([0-9]+)(?=\s|;|$)",sys.stdin.read())
if len(ports)!=1 or not 1<=int(ports[0])<=65535:
    raise SystemExit("Cannot establish the installed web UI port; no unit may be replaced")
print(ports[0])'
}
if [[ "${1:-}" == "--webui-port" ]]; then
  webui_port
  exit $?
fi
if [[ "${1:-}" == "--classify" ]]; then
  changed="$(runtime_changes)"
  if [[ -z "$changed" ]]; then echo "frontend-only"; exit 0; fi
  printf '%s\n' "$changed"; exit 1
fi

TARGET="${1:?usage: ./sync_vps.sh user@host /remote/dir [key] [port]}"
DEST="${2:?missing remote directory}"
KEY="${3:-}"; PORT="${4:-22}"

# Keepalives, because the link to a VPS is not a LAN. Without them a
# stalled transfer is indistinguishable from a slow one: a deploy sat on a
# wedged rsync for over an hour, holding an sshd slot, until every NEW
# connection failed at "timed out during banner exchange" -- which reads
# exactly like a dead box, and is not one.
SSH=(ssh -p "$PORT" -o BatchMode=yes -o StrictHostKeyChecking=accept-new
     -o ServerAliveInterval=15 -o ServerAliveCountMax=4 -o TCPKeepAlive=yes)
[[ -n "$KEY" ]] && SSH+=(-i "$KEY")

# Retry the transfer, resuming what already crossed.
#
# --partial keeps a half-sent file so the retry resumes rather than
# restarting it; --timeout gives up on a stalled socket in 90s instead of
# waiting forever. The retry matters more than either: a deploy that dies
# midway leaves the remote tree PART new and part old, with the stamp
# unwritten, and the next thing anyone does runs against that mixture.
try_rsync() {
  local attempt
  for attempt in 1 2 3; do
    if rsync "$@"; then
      return 0
    fi
    if [[ $attempt -lt 3 ]]; then
      echo "  transfer failed (attempt $attempt/3) -- retrying in $((attempt * 5))s"
      sleep $((attempt * 5))
    fi
  done
  return 1
}

# Same exclusions as deploy_remote.py: never overwrite the remote's own
# credentials or its resume ledger with whatever happens to be local.
#
# One list, used by the dry run AND the transfer, so what is classified is
# exactly what is shipped.
#
#  * Protection state belongs to the DEPLOYMENT, not the checkout. Syncing it
#    would let a developer's local revocation travel to production and
#    unprotect a client's tenant.
#  * .venv without a trailing slash: with one, rsync matches only a DIRECTORY,
#    and a checkout that symlinks its venv at an existing deployment then tries
#    to ship the symlink over the real thing ("could not make way for new
#    symlink: .venv"), and the deploy aborts.
#  * logs/ is the box's own runtime record (job transcripts, reports,
#    incidents). Only *.log was excluded, so the .json files a developer's test
#    runs leave in a local logs/ -- including reports for an account id that
#    exists in production -- were copied into the live directory.
#  * node_modules/ is a build dependency of the frontend, which is built HERE
#    and shipped as dist/. It was 432 MB of dead weight on a small disk.
#  * .claude/ holds agent worktrees (whole checkouts): a 22 Nov dry run would have shipped 9,197
#    of their files into the live directory. *.history.jsonl is local console history.
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"

# Ship only a tree the quick gate passed (gate.sh records it in .gate-passed): the 13 Nov lint failure reached
# HEAD because the full suite is too slow to run before every deploy. SKIP_GATE=1 is the explicit override.
if [[ "${SKIP_GATE:-0}" != "1" ]]; then
  if [[ "$(cat "$SRC_DIR/.gate-passed" 2>/dev/null)" != "$("$SRC_DIR/gate.sh" --tree-id)" ]]; then
    echo "REFUSING to deploy: this tree has not passed ./gate.sh (run it; SKIP_GATE=1 overrides)." >&2
    exit 3
  fi
  echo "  gate: this tree passed ./gate.sh"
fi

# Build the frontend when its source changed since the last build. dist/ is not in git, and a stale one
# shipped silently -- the box served the 9 Nov build for days. The empty VITE_CP_BASE is required, or every
# API call in production goes to localhost:8090.
UI_HASH="$( { git -C "$SRC_DIR" ls-files -s migration-webui; git -C "$SRC_DIR" diff HEAD -- migration-webui; } \
  | shasum -a 256 | cut -c1-40)"
if [[ "${SKIP_UI_BUILD:-0}" != "1" && -d "$SRC_DIR/migration-webui" \
      && "$(cat "$SRC_DIR/migration-webui/dist/.source-hash" 2>/dev/null)" != "$UI_HASH" ]]; then
  echo "  frontend source changed since the last build: building it"
  ( cd "$SRC_DIR/migration-webui" && VITE_CP_BASE="" npm run build >/dev/null ) \
    || { echo "REFUSING to deploy: the frontend build failed (cd migration-webui && npm run build)." >&2; exit 3; }
  n="$(cat "$SRC_DIR"/migration-webui/dist/assets/*.js | grep -c 'localhost:8090' || true)"
  [[ "$n" -le 1 ]] || { echo "REFUSING to deploy: the built frontend calls localhost:8090 ($n times)." >&2; exit 3; }
  echo "$UI_HASH" > "$SRC_DIR/migration-webui/dist/.source-hash"
fi

# One line per deploy on the box (logs/deploys.jsonl), read by the Deploy page's
# "This server" card -- before this, the box knew only its current commit, and the
# page said "No deploys recorded" after five deploys in a day. Best-effort: a failed
# record never fails a deploy that otherwise worked.
record_deploy() {   # $1 commit, $2 restarted (0/1)
  ( cd "$SRC_DIR" && COMMIT="$1" RESTARTED="$2" FILES="${RUNTIME_CHANGES:-}" python3 -c '
import json, os, socket, subprocess, datetime
subject = subprocess.run(["git", "log", "-1", "--format=%s"], capture_output=True, text=True).stdout.strip()
files = [f for f in os.environ.get("FILES", "").split() if f]
print(json.dumps({"at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "commit": os.environ["COMMIT"], "subject": subject,
                  "restarted": os.environ["RESTARTED"] == "1", "files": files[:20],
                  "from": socket.gethostname()}))' ) \
    | "${SSH[@]}" "$TARGET" "mkdir -p $DEST/logs && cat >> $DEST/logs/deploys.jsonl" \
    || echo "  (could not record this deploy on the box -- the deploy itself is unaffected)"
}
SYNC_EXCLUDES=(
  --exclude '.git' --exclude '__pycache__/' --exclude '.pytest_cache/' --exclude '.ruff_cache/'
  --exclude '.venv' --exclude 'scratch/' --exclude 'migration.db*'
  --exclude 'unprotected_domains.json'
  --exclude '*.log' --exclude 'sandbox_manifest*.json' --exclude 'identities*.csv'
  --exclude 'keys/' --exclude 'oauth/' --exclude 'env.sh'
  --exclude 'run_state.json' --exclude 'dms_metrics.json' --exclude '.gate-passed'
  --exclude 'logs/' --exclude 'node_modules/'
  --exclude '.claude/' --exclude '*.history.jsonl'
  --exclude '._*' --exclude '.DS_Store'
)

# What would this change on the box? Compared by CONTENT (-c): a checkout or a
# merge rewrites modification times without changing a byte, and comparing those
# would call every deploy a backend one. If the dry run itself fails, assume the
# worst -- a full deploy is the safe direction.
if WOULD_CHANGE="$(rsync -azcn --out-format='%n' -e "${SSH[*]}" "${SYNC_EXCLUDES[@]}" \
      "$SRC_DIR/" "$TARGET:$DEST/" 2>/dev/null)"; then
  RUNTIME_CHANGES="$(printf '%s\n' "$WOULD_CHANGE" | runtime_changes)"
else
  RUNTIME_CHANGES="(could not compare with the target)"
fi
# An earlier deploy copied code to the box and then stopped before restarting (live: an
# SSH timeout during the syntax check). Its files already match, so the comparison above
# sees nothing -- and the box would keep running the old code. The marker says so.
if "${SSH[@]}" "$TARGET" "test -f $DEST/RESTART_PENDING" 2>/dev/null; then
  RUNTIME_CHANGES="${RUNTIME_CHANGES:+$RUNTIME_CHANGES
}(an earlier deploy copied code to the box but never restarted it)"
fi

# Refuse, before a byte is copied, a deploy that would restart services under a
# running job. Before the copy, not just before the restart: new code on disk under
# old running services is its own mixed state. Live, a printed `ps` warning let a
# deploy go out over a migration -- and later one cut off the repair that runs as a
# THREAD inside bitport-api, which no `ps` can see, so an unfinished repair_runs row
# (started in the last 12 h) counts as busy too. A frontend-only deploy restarts
# nothing and is never refused. DEPLOY_OVER_JOBS=1 is the explicit override.
# DMS, full verification and the fresh campaign also block a release. Their
# Python baseline is pinned even while Google is doing the remote copy.
# A mirror cycle alone is waited out rather than refused: it runs under a minute every
# few minutes and resumes from its markers, so refusing only made the deploy a matter
# of timing by hand. MIRROR_WAIT_SEC bounds the wait; anything else still refuses.
if [[ ( -n "$RUNTIME_CHANGES" || "${FORCE_RESTART:-0}" == "1" ) && "${DEPLOY_OVER_JOBS:-0}" != "1" ]]; then
 WAITED=0; GAP_WAITED=0; GAP_LIMIT="${GAP_MAX_SEC:-$(( ${WAIT_FOR_GAP:-0} * 60 ))}"
 if [[ "${WAIT_FOR_GAP:-0}" != "0" ]]; then
   # shellcheck disable=SC2064
   trap "\"\${SSH[@]}\" \"$TARGET\" \"rm -f '$DEST/logs/deploy_pending'\" >/dev/null 2>&1 || true" EXIT
 fi
 while :; do
  BUSY="$("${SSH[@]}" "$TARGET" "cd '$DEST' 2>/dev/null || exit 0
ps -eo pid=,args= | grep -iE '^ *[0-9]+ +[^ ]*python[0-9.]* +((-[uBEOISsqv]+|-X +[^ ]+|-W +[^ ]+) +)*([^ ]*/)?(main\.py .*(migrate|delta|mirror|discover|run-shard)|(seed_sandbox|reset_target|wipe_target|wipe_tenant|remove_tenant_setup|tally|verify_sample|tenant_verify|dms_migrate|dms_delta_loop|parity_loop|sandbox_campaign|full_setup|workspace_configuration)\.py)'
for db in data/accounts/*/migration.db; do [ -f \"\$db\" ] && .venv/bin/python -c 'import sqlite3,sys
c = sqlite3.connect(\"file:\" + sys.argv[1] + \"?mode=ro\", uri=True)
for r in c.execute(\"SELECT id, started_at FROM repair_runs WHERE finished_at IS NULL AND started_at >= strftime(\x27%Y-%m-%dT%H:%M:%SZ\x27, \x27now\x27, \x27-12 hours\x27)\"): print(\"repair\", r[0], \"unfinished since\", r[1], \"in\", sys.argv[1])' \"\$db\" 2>/dev/null; done; true" 2>/dev/null || true)"
  if [[ -n "$BUSY" ]] && ! grep -qv 'main\.py .*mirror' <<<"$BUSY" && (( WAITED < ${MIRROR_WAIT_SEC:-240} )); then
    (( WAITED == 0 )) && echo "  a mirror cycle is running; waiting for it to finish (up to ${MIRROR_WAIT_SEC:-240}s)"
    sleep 10; WAITED=$((WAITED + 10)); continue
  fi
  # WAIT_FOR_GAP=<minutes> (GAP_MAX_SEC to say it in seconds): a deploy that may wait for the box to go idle instead of being refused. While it waits it touches
  # logs/deploy_pending on the box, which the daily-limit scheduler and the repair backlog read as "start nothing new" -- so
  # the gap after a run is not filled by the next batch before the restart (batches left no idle minute for hours on 8 Nov
  # 2026). The flag is removed when this script ends, restarted or not.
  if [[ -n "$BUSY" ]] && (( GAP_WAITED < GAP_LIMIT )); then
    (( GAP_WAITED == 0 )) && echo "  the box is busy; waiting up to ${WAIT_FOR_GAP} min for an idle gap (new batches are held meanwhile)"
    "${SSH[@]}" "$TARGET" "mkdir -p '$DEST/logs' && touch '$DEST/logs/deploy_pending'" >/dev/null 2>&1 || true
    sleep "${GAP_POLL_SEC:-20}"; GAP_WAITED=$((GAP_WAITED + ${GAP_POLL_SEC:-20})); continue
  fi
  break
 done
  if [[ -n "$BUSY" ]]; then
    echo "  REFUSING to deploy: a restart now would kill what is running on the box:" >&2
    echo "$BUSY" | sed 's/^/    /' >&2
    echo "  Wait for it to finish, or set DEPLOY_OVER_JOBS=1 to deploy anyway." >&2
    exit 3
  fi
fi

# install.sh may choose a nondefault free port and point Caddy there. Refreshing
# the shipped unit must preserve that choice, rather than silently resetting it
# to 8080 and leaving the original UI and /api/queue behind a 502. Read before
# copying; an unreadable/ambiguous installed command aborts without changing files.
WEBUI_PORT=8080
if [[ -n "$RUNTIME_CHANGES" || "${FORCE_RESTART:-0}" == "1" ]]; then
  if ! INSTALLED_WEBUI_EXEC="$("${SSH[@]}" "$TARGET" "systemctl show bitport-webui.service --property=ExecStart --value 2>/dev/null || true")"; then
    echo "  DEPLOY ABORTED: cannot read the installed web UI command." >&2
    exit 1
  fi
  if [[ -n "$INSTALLED_WEBUI_EXEC" ]]; then
    WEBUI_PORT="$(printf '%s' "$INSTALLED_WEBUI_EXEC" | webui_port)" || exit 1
  fi
fi

try_rsync -az --partial --timeout=90 -e "${SSH[*]}" "${SYNC_EXCLUDES[@]}" \
  "$SRC_DIR/" "$TARGET:$DEST/" || exit 1
echo "  synced to $TARGET:$DEST"
# New code is on disk from here on; only a completed restart clears this.
[[ -n "$RUNTIME_CHANGES" ]] && "${SSH[@]}" "$TARGET" "touch $DEST/RESTART_PENDING"

# Second pass, scoped to the built frontend, WITH --delete.
#
# Vite fingerprints every bundle (index-<hash>.js), so each deploy writes a
# new filename and the main rsync -- which has no --delete, deliberately,
# because the remote owns its keys, ledger and logs -- leaves every previous
# one behind forever. Measured on this VPS after ~70 deploys: 70 bundles,
# 50 MB of dist/assets on a box with 3.7 GB of RAM and a small disk, none of
# it reachable.
#
# --delete is safe HERE and nowhere else in this script: `npm run build`
# regenerates dist/ wholesale, so the local copy is the complete and
# authoritative set. Scoping it to one directory is what makes that true --
# a blanket --delete would take the remote's own state with it.
#
# Skipped entirely when there is no local build, so a deploy from a checkout
# that has not run `npm run build` cannot wipe the frontend the remote is
# currently serving.
LOCAL_DIST="$(cd "$(dirname "$0")" && pwd)/migration-webui/dist"
if [[ -f "$LOCAL_DIST/index.html" ]]; then
  try_rsync -az --delete --partial --timeout=90 -e "${SSH[*]}" \
    "$LOCAL_DIST/" "$TARGET:$DEST/migration-webui/dist/" || exit 1
  echo "  frontend dist synced (stale bundles pruned)"
else
  echo "  no local frontend build -- left the remote's dist/ untouched"
fi

# Nothing that runs changed: stop here, before anything that could touch a job
# (dependency install, unit files, permissions, restarts).
if [[ -z "$RUNTIME_CHANGES" && "${FORCE_RESTART:-0}" != "1" ]]; then
  COMMIT="$(cd "$SRC_DIR" && git rev-parse --short HEAD 2>/dev/null || echo unknown)"
  [[ -n "$(cd "$SRC_DIR" && git status --porcelain 2>/dev/null)" ]] && COMMIT="$COMMIT-dirty"
  if ! "${SSH[@]}" "$TARGET" "printf '%s\n' '$COMMIT' > $DEST/DEPLOYED_COMMIT"; then
    echo "  DEPLOY ABORTED: could not record the installed release; completion is unconfirmed." >&2
    exit 1
  fi
  echo "  stamped DEPLOYED_COMMIT=$COMMIT"
  record_deploy "$COMMIT" 0
  echo "  FRONTEND-ONLY: nothing that runs on the box changed, so no service was"
  echo "  restarted and no job was touched. Reload the page to see it."
  exit 0
fi
echo "  restarting, because these changed on the box:"
printf '%s\n' "$RUNTIME_CHANGES" | head -8 | sed 's/^/    /'
[[ $(printf '%s\n' "$RUNTIME_CHANGES" | wc -l) -gt 8 ]] && echo "    ... and more"

# Keep the venv in step with requirements.txt on EVERY deploy, not just the
# one install.sh ran once.
#
# playwright was a real, load-bearing dependency of dwd_helper.py and
# gcloud_browser_auth.py -- imported lazily inside the functions that
# actually drive a browser, which is why `import dwd_helper` alone never
# surfaces a missing install -- and it was never listed in requirements.txt.
# It had been pip-installed by hand at some point and just sat there working
# until the box was rebuilt from scratch, at which point the Setup Wizard
# failed with "ModuleNotFoundError: No module named playwright" on its very
# first click. sync_vps.sh only ever rsyncs code and restarts services; it
# never touched the venv, so fixing requirements.txt alone would not have
# fixed a box already running -- and would not stop the NEXT undeclared
# dependency from doing the same thing on the box after that.
#
# `pip install -r` is idempotent and fast once everything is already
# satisfied, so this costs a few seconds on the common case rather than a
# real install. Failure aborts the deploy the same way a syntax error does
# below -- restarting services against a venv that just failed to update is
# how a "successful" deploy quietly leaves a broken dependency running.
if [[ -f "$(dirname "$0")/requirements.txt" ]]; then
  if ! "${SSH[@]}" "$TARGET" "cd $DEST && .venv/bin/pip install -q -r requirements.txt           $([[ -f requirements-control-plane.txt ]] && echo '-r requirements-control-plane.txt')"; then
    echo "  DEPLOY ABORTED: pip install failed on the target -- the venv may be" >&2
    echo "  half-updated. Nothing was restarted; the previous version is still running." >&2
    exit 1
  fi
  echo "  venv matches requirements.txt"
fi

# The remote is an rsync of the tree, not a git checkout, so anything there
# that asks git what it is running gets no answer -- benchmark_run.py
# recorded every VPS run as commit "unknown", which makes those runs
# incomparable to each other. Stamp what we just shipped.
# Syntax-check with the TARGET's interpreter before anything restarts.
#
# The dev machine and the VPS do not run the same Python (3.14 vs 3.10 here),
# and newer syntax parses locally while being a SyntaxError there -- nested
# same-type quotes in an f-string (PEP 701, 3.12+) did exactly this: the file
# imported fine in every local test and the VPS refused to parse it at all.
# A restart on top of that gives you a service that is down for a reason
# nothing in the deploy output mentions.
if ! "${SSH[@]}" "$TARGET" "cd $DEST && .venv/bin/python3 -m compileall -q . \
        -x '(\.venv|node_modules|migration-webui)'"; then
  echo "  DEPLOY ABORTED: the synced code does not compile under the target's Python." >&2
  echo "  Nothing was restarted; the previous version is still running." >&2
  exit 1
fi
echo "  syntax ok under the target's Python"

REPO="$(dirname "$0")"
COMMIT="$(cd "$REPO" && git rev-parse --short HEAD 2>/dev/null || echo unknown)"
DIRTY="$(cd "$REPO" && git status --porcelain 2>/dev/null)"
if [[ -n "$DIRTY" ]]; then
  COMMIT="$COMMIT-dirty"
fi
if ! "${SSH[@]}" "$TARGET" "printf '%s\n' '$COMMIT' > $DEST/DEPLOYED_COMMIT"; then
    echo "  DEPLOY ABORTED: could not record the installed release; completion is unconfirmed." >&2
    exit 1
  fi
echo "  stamped DEPLOYED_COMMIT=$COMMIT"
record_deploy "$COMMIT" 1

# Say it out loud. Both of these shipped silently once and cost real time to
# untangle: a deploy stamped 204168a-dirty -- code matching no commit, so
# neither reproducible nor revertable -- while nine commits sat unpushed on
# a single box with no copy anywhere. Warn, never block: a hotfix from a
# dirty tree is a legitimate thing to want at 3am. The point is that the
# operator knows which one they just did.
if [[ -n "$DIRTY" ]]; then
  echo "  WARNING: deployed from a DIRTY tree -- what is now running matches" >&2
  echo "           no commit, cannot be reproduced, and cannot be reverted to." >&2
  echo "$DIRTY" | head -5 | sed 's/^/             /' >&2
  [[ $(echo "$DIRTY" | wc -l) -gt 5 ]] && echo "             ... $(echo "$DIRTY" | wc -l) files total" >&2
fi
if UPSTREAM="$(cd "$REPO" && git rev-parse --abbrev-ref '@{upstream}' 2>/dev/null)"; then
  AHEAD="$(cd "$REPO" && git rev-list --count "$UPSTREAM"..HEAD 2>/dev/null || echo 0)"
  if [[ "$AHEAD" != "0" ]]; then
    echo "  WARNING: $AHEAD commit(s) not pushed to $UPSTREAM -- this deploy" >&2
    echo "           exists only on this machine and the target." >&2
  fi
fi

# Restart both servers, then PROVE each restart happened.
#
# Prefers systemd (see systemd/README.md) when bitport-webui.service is
# installed -- real supervision (auto-restart on crash, starts on boot)
# beats the nohup+pid-file+kill-by-port dance this replaces, which stays
# below only as a fallback for a box that hasn't had systemd/*.service
# copied onto it yet.
# Install unit files before restarting anything.
#
# systemd/*.service was documented as a one-time manual copy, so every later
# edit to a unit stayed on the dev machine while the VPS kept running the
# version installed months earlier. Found live: xvfb.service existed in the
# repo and had never been installed at all, so the virtual display the whole
# browser-automation path depends on was an unmanaged process that would not
# have survived a reboot.
#
# --no-reload on the copy, then one daemon-reload: cheap, idempotent, and it
# makes the units in git the units that actually run.
#
# *.timer as well as *.service: a timer left out of this copy sits in git
# looking installed and never fires, which is the same shape as the
# xvfb.service problem above. Timers are also enabled here -- an installed
# timer that nobody started is indistinguishable from one that does not
# exist, and "did the backup run" is not a question to answer in an
# incident.
if [[ -d "$(cd "$(dirname "$0")" && pwd)/systemd" ]]; then
  SD="$(cd "$(dirname "$0")" && pwd)/systemd"
  RENDERED_UNITS="$(mktemp -d)"
  for unit in "$SD/"*.service "$SD/"*.timer; do
    [[ -f "$unit" ]] || continue
    render_unit "$DEST" "$WEBUI_PORT" < "$unit" > "$RENDERED_UNITS/$(basename "$unit")" || exit 1
  done
  SD="$RENDERED_UNITS"
  if rsync -az -e "${SSH[*]}" "$SD/"*.service "$TARGET:/etc/systemd/system/" 2>/dev/null; then
    if compgen -G "$SD/"'*.timer' >/dev/null; then
      rsync -az -e "${SSH[*]}" "$SD/"*.timer "$TARGET:/etc/systemd/system/" 2>/dev/null || true
    fi
    "${SSH[@]}" "$TARGET" "systemctl daemon-reload" >/dev/null 2>&1 && \
      echo "  systemd units installed"
    # A library upgrade must never restart a running migration (13 Nov 2026: needrestart restarted every
    # bitport-* unit after an unattended upgrade and the DMS import died). Units restart by a deploy only.
    if [[ -f systemd/needrestart-bitport.conf ]]; then
      "${SSH[@]}" "$TARGET" "mkdir -p /etc/needrestart/conf.d" >/dev/null 2>&1 && \
        rsync -az -e "${SSH[*]}" systemd/needrestart-bitport.conf \
          "$TARGET:/etc/needrestart/conf.d/bitport.conf" 2>/dev/null && \
        echo "  needrestart: bitport units are never restarted by an upgrade"
    fi
    for t in $(cd "$SD" && ls *.timer 2>/dev/null); do
      if "${SSH[@]}" "$TARGET" "systemctl enable --now $t" >/dev/null 2>&1; then
        echo "  timer enabled: $t"
      else
        echo "  WARNING: could not enable $t -- it will not fire" >&2
      fi
    done
  fi
fi

if "${SSH[@]}" "$TARGET" "systemctl list-unit-files bitport-webui.service >/dev/null 2>&1"; then
  # bitport-fleet too, and it is not an afterthought: it was missing for
  # long enough that the running fleet_agent.py was FIFTEEN DAYS older than
  # the file beside it. A change to it deployed, appeared to deploy, and
  # changed nothing -- which is the exact failure this script's own header
  # is about, one service short. Restarted with `|| true` because a box that
  # never enabled it must not fail an otherwise good deploy.
  # Permissions BEFORE the restart. rsync -a preserves the sending side's
  # modes, so a file that is 644 on a developer's laptop lands 644 here --
  # which is how a deploy quietly re-opens what harden.sh just closed. Run
  # every time rather than once, because "once" is only true until the next
  # deploy.
  "${SSH[@]}" "$TARGET" "cd '$DEST' && [ -f harden.sh ] && bash harden.sh '$DEST' >/dev/null 2>&1 || true"

  # Warn before the restart that is about to kill it, not just clean up the
  # wreckage after. api_server.py's own _reconcile_full_setup_state() already
  # explains the mechanism: full_setup.py drives a real browser through a
  # 15+ minute gcloud/DWD flow, and restarting bitport-api kills it mid-run
  # -- KillMode=process does not save it, because a run interrupted at the
  # gcloud phase is not "genuinely still working" in the sense that
  # survives its parent restarting. Confirmed live, more than once: a
  # deploy shipped mid-run, the operator's Quick Setup died silently at
  # whatever phase it was in, and the only trace was a stale progress file
  # someone had to notice and go diagnose from scratch.
  #
  # Warn, never block -- same reasoning as the dirty-tree warning above: a
  # fix that cannot wait is a legitimate thing to ship anyway. This is
  # what makes that a CHOICE instead of an accident.
  # seed_sandbox.py is at least as exposed as full_setup.py, and possibly
  # more: webui.py's own Job launcher does not even pass
  # start_new_session=True (full_setup.py's does), so a seed/reset child
  # sits in the SAME process group as api_server.py/webui.py and has no
  # protection of its own from a restart at all.
  RUNNING_SETUP="$("${SSH[@]}" "$TARGET" "ps -eo args= | grep -E 'full_setup\.py|seed_sandbox\.py' | grep -v grep" 2>/dev/null || true)"
  if [[ -n "$RUNNING_SETUP" ]]; then
    echo "  WARNING: a full_setup.py or seed_sandbox.py run is IN PROGRESS on" >&2
    echo "           the target -- this restart will kill it (neither" >&2
    echo "           survives bitport-webui/bitport-api restarting). It will" >&2
    echo "           need a full re-run, not a resume." >&2
    echo "$RUNNING_SETUP" | sed 's/^/           /' >&2
  fi

  "${SSH[@]}" "$TARGET" "systemctl restart bitport-webui bitport-api; \
    systemctl restart bitport-fleet 2>/dev/null || true; sleep 2; \
    if systemctl is-active --quiet bitport-webui && systemctl is-active --quiet bitport-api; then \
      echo '  restarted via systemd: bitport-webui, bitport-api both active'; \
      rm -f $DEST/RESTART_PENDING; \
      systemctl is-active --quiet bitport-fleet && echo '  restarted via systemd: bitport-fleet active'; \
    else \
      echo '  RESTART DID NOT TAKE: one or both services failed to start' >&2; \
      systemctl status bitport-webui bitport-api --no-pager -l | tail -30; exit 1; \
    fi"
  exit $?
fi

# Fallback: no systemd units on this box. Two failure modes the PID-file
# approach alone misses, both of which report success:
#
#  * Killing by PID file misses an instance started some other way. The new
#    process then cannot bind the port and dies, while curl still gets 200
#    from the old one -- so a stale server looks like a fresh deploy. Kill
#    whatever holds the port instead; that is the thing serving the browser.
#  * `pkill -f webui` cannot be used at all here: ssh passes this whole string
#    as one argument, so the remote shell's own command line contains the
#    pattern and pkill kills the command running it.
#
# The final check compares the listening PID against the one just started. If
# they differ, something else owns the port and the deploy did not take.
PORT_UI="$WEBUI_PORT"
"${SSH[@]}" "$TARGET" "set -u; cd $DEST; \
  OLD=\$(ss -ltnp 'sport = :$PORT_UI' 2>/dev/null | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2); \
  if [ -n \"\${OLD:-}\" ]; then kill \"\$OLD\" 2>/dev/null; fi; \
  for i in 1 2 3 4 5 6 7 8 9 10; do \
    ss -ltn 'sport = :$PORT_UI' 2>/dev/null | grep -q LISTEN || break; sleep 1; done; \
  nohup .venv/bin/python webui.py --port $PORT_UI > webui.log 2>&1 & \
  NEW=\$!; echo \$NEW > webui.pid; sleep 4; \
  LIVE=\$(ss -ltnp 'sport = :$PORT_UI' 2>/dev/null | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2); \
  CODE=\$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:$PORT_UI/); \
  if [ \"\${LIVE:-}\" = \"\$NEW\" ] && { [ \"\$CODE\" = 200 ] || [ \"\$CODE\" = 302 ]; }; then \
    echo \"  restarted: pid \$NEW serving HTTP \$CODE\"; \
  else \
    echo \"  RESTART DID NOT TAKE: started \$NEW but pid \${LIVE:-none} owns the port (HTTP \$CODE)\"; \
    tail -5 webui.log; exit 1; \
  fi"
