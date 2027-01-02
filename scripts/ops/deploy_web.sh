#!/usr/bin/env bash
# Put the web page (migration-webui) on l3novo: build it, keep the one it replaces, copy, check what is served, log it.
#
#   scripts/ops/deploy_web.sh          the committed page (VITE_WORKSPACE_UI=0 in front: the interface before 28 Dec 2026)
#   scripts/ops/deploy_web.sh --back   the page the last deploy replaced
#
# Restarts nothing: webui.py reads the files on every request. Refuses (exit 2) while a job is active, as deploy_patch.sh does.
# It was typed by hand for each of the first 13 deploys (lesson 189).
set -euo pipefail
cd "$(dirname "$0")/../.."
BOX=${BOX:-root@100.79.158.38}; KEY=${KEY:-$HOME/.ssh/bitport_lenovo}; DIR=${DIR:-/opt/bitport}
HEAD=$(git rev-parse --short HEAD); NEW=/root/web-new; BACK=${1:-}
if [ "$BACK" != --back ]; then
  [ -z "$(git status --porcelain -- migration-webui ':!migration-webui/node_modules')" ] || { echo "commit migration-webui first: the log names the commit"; exit 4; }
  ( cd migration-webui && VITE_CP_BASE="" npm run build )
  # One inert placeholder in Settings; more means every API call would go to localhost.
  [ "$(cat migration-webui/dist/assets/*.js | grep -c localhost:8090)" = 1 ] || { echo "the build points at localhost:8090"; exit 5; }
  rsync -a --delete -e "ssh -i $KEY" migration-webui/dist/ "$BOX:$NEW/"
fi
ssh -i "$KEY" "$BOX" "DIR=$DIR HEAD=$HEAD NEW=$NEW BACK=$BACK bash -s" <<'REMOTE'
set -euo pipefail
cd "$DIR"
.venv/bin/python -c 'import job_admission, sys; a = job_admission.list_active(); print("jobs:", a); sys.exit(1 if a else 0)' 2>/dev/null || { echo "REFUSED: a job is active"; exit 2; }
if [ "$BACK" = --back ]; then
  NEW=$(grep '"migration-webui/dist"' logs/deploys.jsonl | tail -1 | .venv/bin/python -c 'import json, sys; print(json.loads(sys.stdin.read())["rollback"])')
  HEAD="back to $NEW"
fi
[ -s "$NEW/index.html" ] || { echo "no page in $NEW"; exit 3; }
KEPT=/root/rollback-$(date -u +%Y%m%dT%H%M%SZ)/dist
mkdir -p "$(dirname "$KEPT")"; cp -a migration-webui/dist "$KEPT"
# The new chunks first and index.html last; the old chunks stay, so a tab that is open keeps working (about 2 MB a deploy).
cp -r "$NEW/assets/." migration-webui/dist/assets/
( cd "$NEW" && find . -mindepth 1 -maxdepth 1 ! -name assets ! -name index.html -exec cp -r {} "$DIR/migration-webui/dist/" \; )
cp "$NEW/index.html" migration-webui/dist/index.html
page=$(curl -fsS http://127.0.0.1:8080/app/)
[ "$page" = "$(cat "$NEW/index.html")" ] || { echo "FAILED: /app/ does not serve this page; the old one is in $KEPT"; exit 6; }
for f in $(grep -oE '/app/assets/[^"]+' "$NEW/index.html"); do curl -fsS -o /dev/null "http://127.0.0.1:8080$f"; done
printf '{"at": "%s", "commit": "%s", "files": ["migration-webui/dist"], "restart": [], "rollback": "%s"}\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$HEAD" "$KEPT" >> logs/deploys.jsonl
echo "live: $HEAD; the page before it is in $KEPT"
REMOTE
