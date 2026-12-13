#!/bin/sh
# Live view of the T4 lab while an experiment runs: which path each user is on,
# each path's capacity and any rate limit the scheduler put on a user. Ctrl-C to stop.
X() { docker exec "clab-harness-2p-$1" sh -c "$2" 2>/dev/null; }
rate() { X "$1" "tc qdisc show dev $2" | grep -o 'rate [0-9.]*[KMG]bit' | cut -d' ' -f2; }
path() { X edge1 "ip route show table $1" | grep -q 10.1.1.1 && echo p1 || echo p2; }
printf '%-9s %-9s %-9s %-10s %-10s %s\n' time "A on" "B on" "p1 cap" "p2 cap" "B limit"
while true; do
  printf '%-9s %-9s %-9s %-10s %-10s %s\n' "$(date +%T)" "$(path 101)" "$(path 102)" \
    "$(rate p1 eth2)" "$(rate p2 eth2)" "$(rate userB eth1 || true)"
  sleep 1
done
