#!/bin/bash
# Exits (printing why) on the first piece of news from the VM or l3novo; silent otherwise.
VM=(ssh -o ConnectTimeout=60 -F /Users/aryan/Documents/Codex/fp2-vm/fableplan2/ssh.config lima-fableplan2 sudo bash -s)
L3=(ssh -o ConnectTimeout=60 -i /Users/aryan/.ssh/bitport_lenovo root@100.79.158.38 bash -s)
vm_state() { "${VM[@]}" <<'EOF'
cd /opt/bitport/logs
echo "units $(systemctl list-units 'fp2-*' --no-legend --state=active | awk '{print $1}' | sort | tr '\n' ' ')"
echo "results $(cat campaigns/fp2-vm-*/results.jsonl 2>/dev/null | wc -l)"
echo "inc $(grep -c INCIDENT incidents/feed.log)"
EOF
}
l3_state() { "${L3[@]}" <<'EOF'
cd /opt/bitport
s=$(ls -td /root/seed300-* | head -1)
echo "seed $(systemctl list-units "bitport-seed300*" --no-legend | awk "{print \$4}" | head -1) failed=$(grep ' FAILED:' $s/seed.log | grep -vc userRateLimitExceeded) exit=$(grep -c 'seed exit' $s/seed.log)"
echo "inc $(grep -c INCIDENT logs/incidents/feed.log)"
echo "badDelta $(grep 'account=7 job=delta' logs/incidents/feed.log | grep FINISHED | grep -vc 'rc=0')"
P=$(pgrep -f 'seed_sandbox[.]py --confirm' | head -1); r=$( [ -n "$P" ] && ps -o rss= -p $P || echo 0)
[ "${r:-0}" -gt 13500000 ] && echo "RSS HIGH $r" || echo "rss ok"
d=$(pgrep -f 'account-id 7 delta' | head -1); [ -n "$d" ] && [ "$(ps -o etimes= -p $d)" -gt 1800 ] && echo "DELTA SLOW $(ps -o etimes= -p $d)s" || echo "delta ok"
EOF
}
base_vm=$(vm_state); base_l3=$(l3_state)
[ -z "$base_vm" ] && { echo "VM unreachable at start"; exit 0; }
[ -z "$base_l3" ] && { echo "l3novo unreachable at start"; exit 0; }
fails=0
for i in $(seq 1 360); do          # up to 6 h, a look every minute
  sleep 60
  v=$(vm_state); l=$(l3_state)
  if [ -z "$v" ] || [ -z "$l" ]; then fails=$((fails+1)); [ $fails -ge 10 ] && { echo "UNREACHABLE: vm=[${v:0:20}] l3=[${l:0:20}]"; exit 0; }; continue; fi
  fails=0
  if [ "$v" != "$base_vm" ] || [ "$l" != "$base_l3" ]; then
    echo "$(date -u +%H:%MZ) NEWS"; echo "VM was:"; echo "$base_vm"; echo "VM now:"; echo "$v"; echo "L3 was:"; echo "$base_l3"; echo "L3 now:"; echo "$l"; exit 0
  fi
done
echo "6 h quiet"
