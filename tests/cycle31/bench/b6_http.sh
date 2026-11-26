#!/usr/bin/env bash
# B6: 1000 x GET /api/status from this Mac. The test host firewall is not touched: requests go through an SSH tunnel
# (ssh -L), identical for both modes. One curl process (connection reused through a curl config file). Output: time_total per request.
# usage: b6_http.sh <label> <local_tunnel_port> <outdir>
set -euo pipefail
label=$1; port=$2; outdir=$3; mkdir -p "$outdir"
cfg=$(mktemp)
for i in $(seq 1 1000); do printf 'url = "http://127.0.0.1:%s/api/status"\noutput = "/dev/null"\n' "$port" >> "$cfg"; done
curl -s -K "$cfg" -w '%{time_total} %{http_code} %{size_download}\n' > "$outdir/$label.txt"
rm -f "$cfg"
python3 - "$label" "$outdir/$label.txt" <<'PY'
import sys, statistics
rows = [l.split() for l in open(sys.argv[2]) if l.strip()]
v = sorted(float(r[0]) * 1000 for r in rows)
bad = sum(1 for r in rows if r[1] != "200")
q = lambda p: v[min(len(v) - 1, int(len(v) * p / 100))]
print(f"{sys.argv[1]}: n={len(v)} non200={bad} p50={q(50):.1f} ms p90={q(90):.1f} p99={q(99):.1f} max={v[-1]:.1f} mean={statistics.mean(v):.1f}")
PY
