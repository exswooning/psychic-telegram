#!/bin/bash
# One cheap look at everything (fableplan2 VM campaign, l3novo seed, dharan Mirror). Read-only. ~25 lines of output.
VM=(ssh -o ConnectTimeout=30 -F /Users/aryan/Documents/Codex/fp2-vm/fableplan2/ssh.config lima-fableplan2 sudo bash -s)
L3=(ssh -o ConnectTimeout=60 -i "$HOME/.ssh/bitport_lenovo" root@100.79.158.38 bash -s)
echo "== VM (account 3, a. -> b.) $(date -u +%H:%MZ)"
"${VM[@]}" <<'EOF' || echo "VM unreachable"
cd /opt/bitport/logs
systemctl list-units 'fp2-*' --no-legend | awk '{print "unit", $1, $4}'
f=$(ls -t campaigns/fp2-vm-*/results.jsonl 2>/dev/null | head -1)
[ -n "$f" ] && python3 -c "
import json, collections, sys
rows=[json.loads(l) for l in open('$f')]
print('${f%%/results.jsonl}', len(rows), dict(collections.Counter(r['status'] for r in rows)))
for r in rows[-3:]: print('  ', r['id'], r['status'], (r.get('reason') or '')[:110])"
grep INCIDENT incidents/feed.log | tail -2 | cut -c1-140
EOF
echo "== l3novo"
"${L3[@]}" <<'EOF' || echo "l3novo unreachable"
cd /opt/bitport
s=$(ls -td /root/seed300-* | head -1)
echo "seed $(systemctl list-units 'bitport-seed300*' --no-legend | awk '{print $1, $4}' | head -1)"
grep "in flight" $s/seed.log | tail -1 | cut -c1-120
echo "  Drive owed $(grep -c 'Drive owed' $s/seed.log), failed $(grep -c ' FAILED:' $s/seed.log), exits $(grep -c 'seed exit' $s/seed.log)"
[ -f /root/inventory-scan/scan.log ] && echo "inventory scan: $(systemctl list-units 'bitport-inventory-scan*' --no-legend | awk '{print $1,$3}' | tr '\n' ' ') | $(tail -1 /root/inventory-scan/scan.log | cut -c1-120)"
echo "dharan mirror: $(grep -E '^MIRROR' logs/7/mirror.log | tail -1 | cut -c1-200)"
.venv/bin/python -c "
import sqlite3; c=sqlite3.connect('file:data/accounts/7/migration.db?mode=ro',uri=True)
print('  held deletions awaiting:', c.execute(\"select count(*) from mirror_deletions where status='awaiting'\").fetchone()[0])" 2>/dev/null
grep INCIDENT logs/incidents/feed.log | tail -2 | cut -c1-140
EOF
