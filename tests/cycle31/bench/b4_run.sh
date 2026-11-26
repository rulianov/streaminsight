#!/usr/bin/env bash
# B4 on 198.51.100.59: media API timings (frame index, 50 frame grabs, proxy, captions job) on one 10 min capture from SRT 55007, A-B-A-B.
set -uo pipefail
B=/opt/si-c31; R=$B/results/B4; mkdir -p $R
for lab in A1:native B1:docker A2:native B2:docker; do
  l=${lab%%:*}; mode=${lab##*:}; port=18080; [[ $mode == native ]] && port=18081
  $B/ctl.sh prep $mode 0 >> $R/progress.log 2>&1
  install -d -o 5931 -g 5931 $B/data/captures
  cp $B/ref/ref.ts $B/data/captures/ref.ts; chown 5931:5931 $B/data/captures/ref.ts
  sync; echo 3 > /proc/sys/vm/drop_caches
  $B/ctl.sh start $mode >> $R/progress.log 2>&1
  python3 $B/b4.py B4-$l $mode $port "$($B/ctl.sh cgroup $mode)" $R /opt/si-c31/data/captures/ref.ts >> $R/progress.log 2>&1 || echo "b4 failed $l" >> $R/progress.log
  $B/ctl.sh stop; sleep 10
done
rm -f $B/data/captures/ref.ts
echo "B4 ALL DONE" >> $R/progress.log
