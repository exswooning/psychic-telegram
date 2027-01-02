#!/usr/bin/env bash
# Deploy one commit range to l3novo by patch (docs/OPERATIONS.md, "Deploying"): the box's files are not HEAD, so only
# the diff BASE..HEAD of the named files is applied, after checking each box file is exactly BASE's version.
#
#   scripts/ops/deploy_patch.sh BASE "file1.py file2.py" ["bitport-api bitport-webui"]
#
# Refuses (exit 2) while any job is active: it was typed by hand before, and on 26 Dec 2026 a pipe into grep hid
# Python's refusal, so the API restarted under a live verify (it survived: KillMode=process; lesson 121).
# Exit 3: a box file is not BASE's version (nothing changed). The third argument is the units to restart after it.
set -euo pipefail
BASE=${1:?base commit}; FILES=${2:?space-separated files}; UNITS=${3:-}
BOX=${BOX:-root@100.79.158.38}; KEY=${KEY:-$HOME/.ssh/bitport_lenovo}; DIR=${DIR:-/opt/bitport}
HEAD=$(git rev-parse --short HEAD)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
read -r -a files <<<"$FILES"
git diff "$BASE" HEAD -- "${files[@]}" > "$tmp/change.patch"
[ -s "$tmp/change.patch" ] || { echo "nothing differs between $BASE and HEAD for: $FILES"; exit 0; }
: > "$tmp/expect.txt"
for f in "${files[@]}"; do
  if git cat-file -e "$BASE:$f" 2>/dev/null; then
    printf '%s %s\n' "$f" "$(git show "$BASE:$f" | shasum | cut -c1-10)" >> "$tmp/expect.txt"
  else
    printf '%s %s\n' "$f" "NEW" >> "$tmp/expect.txt"
  fi
done
scp -q -i "$KEY" "$tmp/change.patch" "$tmp/expect.txt" "$BOX:/root/"
ssh -i "$KEY" "$BOX" "DIR=$DIR HEAD=$HEAD UNITS='$UNITS' bash -s" <<'REMOTE'
set -euo pipefail
cd "$DIR"
if ! .venv/bin/python -c 'import job_admission, sys; a = job_admission.list_active(); print("jobs:", a); sys.exit(1 if a else 0)' 2>/dev/null; then
  echo "REFUSED: a job is active; nothing changed"; exit 2
fi
while read -r f h; do
  if [ "$h" = NEW ]; then [ ! -e "$f" ] || { echo "REFUSED: $f exists on the box but is new in this range"; exit 3; }
  else [ "$(shasum "$f" | cut -c1-10)" = "$h" ] || { echo "REFUSED: $f on the box is not the base version"; exit 3; }; fi
done < /root/expect.txt
T=$(date -u +%Y%m%dT%H%M%SZ); mkdir -p "/root/rollback-$T"
while read -r f h; do [ "$h" = NEW ] || cp --parents "$f" "/root/rollback-$T/"; done < /root/expect.txt
patch -p1 --forward --dry-run < /root/change.patch > /dev/null
patch -p1 --forward --no-backup-if-mismatch < /root/change.patch
py=$(awk '$1 ~ /\.py$/ {print $1}' /root/expect.txt)
[ -z "$py" ] || .venv/bin/python -m py_compile $py
for u in $UNITS; do systemctl restart "$u"; done
sleep 5; for u in $UNITS; do echo "$u: $(systemctl is-active "$u")"; done
files_json=$(awk '{printf "%s\"%s\"", (NR>1?", ":""), $1}' /root/expect.txt)
units_json=$(for u in $UNITS; do printf '"%s" ' "$u"; done | sed 's/" "/", "/g; s/ $//')
echo "{\"at\": \"$(date -u +%FT%TZ)\", \"commit\": \"$HEAD\", \"files\": [$files_json], \"restart\": [$units_json], \"rollback\": \"/root/rollback-$T\"}" >> logs/deploys.jsonl
tail -1 logs/deploys.jsonl
REMOTE
