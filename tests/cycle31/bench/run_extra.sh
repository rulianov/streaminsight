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
# extra repeats of the borderline 36-input case (added after the first A-B-A-B showed docker +2.7 % CPU)
run B1c36-A3 native 3 60 900 "" $P12
run B1c36-B3 docker 3 60 900 "" $P12
log "EXTRA DONE"
