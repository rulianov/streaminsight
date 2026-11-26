#!/usr/bin/env bash
# B3 on 198.51.100.59: 120 s simultaneous capture on 14 SRT inputs (A-B-A-B), then 10 GiB dd oflag=direct inside/outside the container.
set -uo pipefail
B=/opt/si-c31; R=$B/results/B3; mkdir -p $R
log() { echo "$(date -Is) $*" | tee -a $R/progress.log; }
for lab in A1:native B1:docker A2:native B2:docker; do
  l=${lab%%:*}; mode=${lab##*:}; port=18080; [[ $mode == native ]] && port=18081
  log "START capture $l $mode"
  $B/ctl.sh prep $mode 1 >> $R/progress.log 2>&1
  sync; echo 3 > /proc/sys/vm/drop_caches
  $B/ctl.sh start $mode >> $R/progress.log 2>&1
  python3 $B/b3.py B3cap-$l $mode $port "$($B/ctl.sh cgroup $mode)" $R >> $R/progress.log 2>&1 || log "b3 failed"
  $B/ctl.sh stop; sleep 15
done
for lab in A1:native B1:docker A2:native B2:docker; do
  l=${lab%%:*}; mode=${lab##*:}
  log "START dd $l $mode"
  $B/ctl.sh prep $mode 0 >> $R/progress.log 2>&1
  $B/ctl.sh start $mode >> $R/progress.log 2>&1; sleep 25
  sync; echo 3 > /proc/sys/vm/drop_caches
  F=/opt/si-c31/data/captures/ddtest.bin
  if [[ $mode == docker ]]; then
    docker exec si-c31-streamscope dd if=/dev/zero of=$F bs=1M count=10240 oflag=direct 2> $R/dd-$l-inside.txt
  else
    dd if=/dev/zero of=$F bs=1M count=10240 oflag=direct 2> $R/dd-$l-outside.txt
  fi
  rm -f $F; sync; sleep 5
  dd if=/dev/zero of=$F bs=1M count=10240 oflag=direct 2> $R/dd-$l-hostref.txt
  rm -f $F
  $B/ctl.sh stop; sleep 10
done
rm -rf $B/data/captures/*.ts
log "B3 ALL DONE"
