#!/usr/bin/env bash
# 6.3 /api/files with 2000+ synthetic files (si5-perf/, 1990 tiny TS files in captures/): equality and latency, gate P p95 <= 1.5 x L p95. Both scan NFS.
source "$(dirname "$0")/common.sh"
tools_start; media_ensure || exit 1
n=$(LX sh -c "ls $CAPS/si5-perf 2>/dev/null | wc -l" | tr -d ' ')
if [[ "$n" -lt 1990 ]]; then
  LXI python - "$CAPS/si5-perf" <<'PY'
import os, sys, time
from concurrent.futures import ThreadPoolExecutor
d = sys.argv[1]; os.makedirs(d, exist_ok=True); now = time.time()
def mk(i):   # NFS file creation costs ~1.3 s per file sequentially on this share (finding): 48 threads
    p = f"{d}/p{i:04d}.ts"
    with open(p, "wb") as f: f.write(bytes([0x47, 0, 0x10, 0x10]) + bytes(184))
    os.utime(p, (now - i - 100, now - i - 100))
with ThreadPoolExecutor(48) as ex: list(ex.map(mk, range(1990)))
PY
fi
n=$(LX sh -c "ls $CAPS/si5-perf | wc -l" | tr -d ' '); [[ "$n" -ge 1990 ]] && ok "$n synthetic files in captures/si5-perf" || bad "only $n synthetic files"
sleep 2
absorb < <(T listperf.py "$LSVC" "$PSVC" 40 1)
echo "  concurrency 4:"; absorb < <(T listperf.py "$LSVC" "$PSVC" 40 4)
finish
