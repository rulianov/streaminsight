#!/usr/bin/env bash
# Runs on the Mac: A-B-A-B, 14 SRT inputs live, tunnel + on-host loopback timing.
cd "$(dirname "$0")"; OUT=b6; mkdir -p $OUT
for lab in A1:native:18081 B1:docker:18080 A2:native:18081 B2:docker:18080; do
  IFS=: read l mode port <<<"$lab"
  ssh root@198.51.100.59 "cd /opt/si-c31; ./ctl.sh prep $mode 1 >/dev/null; sync; echo 3 > /proc/sys/vm/drop_caches; ./ctl.sh start $mode; sleep 90"
  ssh -f -N -o ExitOnForwardFailure=yes -L 28080:127.0.0.1:$port root@198.51.100.59; sleep 2
  ./b6_http.sh B6-$l-tunnel 28080 $OUT | tee -a $OUT/summary.txt
  pkill -f "L 28080:127.0.0.1:$port root@198.51.100.59"
  ssh root@198.51.100.59 "python3 - <<'PY'
import time, urllib.request
v=[]
for i in range(1000):
    t=time.time(); urllib.request.urlopen('http://127.0.0.1:$port/api/status').read(); v.append((time.time()-t)*1000)
v.sort(); print('B6-$l-onhost (new connection each, python urllib): n=1000 p50=%.1f ms p99=%.1f max=%.1f' % (v[500], v[990], v[-1]))
PY
cd /opt/si-c31; ./ctl.sh stop" | tee -a $OUT/summary.txt
  sleep 5
done
echo B6 done
