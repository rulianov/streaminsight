#!/usr/bin/env bash
# Cycle 31 SRT benchmark orchestration on 198.51.100.59: A-B-A-B (native, docker, native, docker) per benchmark. Run as root.
# Sequence per run: ctl prep (fresh data dir + identical config) -> sync + drop_caches (test host only) -> start mode -> bench.py.
set -uo pipefail
B=/opt/si-c31; R=$B/results; mkdir -p $R
P12="55007 55005 55011 55003 55001 55008 55006 55009 55012 55004 55002 55010"
log() { echo "$(date -Is) $*" | tee -a $R/progress.log; }
run() {  # label mode per warm dur [idle] ports...
  local label=$1 mode=$2 per=$3 warm=$4 dur=$5 idle=$6; shift 6
  log "START $label ($mode per=$per ports=$*)"
  $B/ctl.sh prep $mode "$per" "$@" >> $R/progress.log 2>&1
  sync; echo 3 > /proc/sys/vm/drop_caches
  $B/ctl.sh start $mode >> $R/progress.log 2>&1
  local port=18080; [[ $mode == native ]] && port=18081
  local cg; cg=$($B/ctl.sh cgroup $mode)
  python3 $B/bench.py "$label" $mode $port "$cg" $warm $dur $R/$label ${idle:+--idle} >> $R/progress.log 2>&1 || log "bench failed $label"
  journalctl -t si-c31-streamscope -u si-c31-native --since "-$((warm+dur+240)) sec" --no-pager 2>/dev/null | grep -v '"event": "cache.cycle"' | tail -n 60 > $R/$label/journal-tail.txt
  $B/ctl.sh stop >> $R/progress.log 2>&1
  log "END $label"
  sleep 20
}
# per-input run: 14 ports x 1 (B1a), 14 x 2 (B1c-28), 12 x 3 (B1c-36), idle (B5)
for rep in 1 2; do
  run B1a-A$rep native 1 60 1200 "" 
  run B1a-B$rep docker 1 60 1200 ""
done
for rep in 1 2; do
  run B1c28-A$rep native 2 60 900 ""
  run B1c28-B$rep docker 2 60 900 ""
done
for rep in 1 2; do
  run B1c36-A$rep native 3 60 900 "" $P12
  run B1c36-B$rep docker 3 60 900 "" $P12
done
for rep in 1 2; do
  run B5-A$rep native 0 60 900 idle
  run B5-B$rep docker 0 60 900 idle
done
log "ALL DONE"
