#!/usr/bin/env bash
# Same comparison on legacy-core and pq-service: alignment/compare exact, scores within tolerance, CSV equal.
# Set REAL_REF / REAL_OUT (absolute paths of a real capture pair already on the data PVC) to also compare real content.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
command -v python3 >/dev/null || { bad "python3 needed"; finish; exit 1; }
compare_pair() { # label extended ref out...
  local label="$1" ext="$2" ref="$3"; shift 3
  local outs="" o; for o in "$@"; do outs+="{\"path\":\"$o\"},"; done; outs="[${outs%,}]"
  local body="{\"reference\":{\"path\":\"$ref\"},\"outputs\":$outs,\"model\":\"hd\",\"extended\":$ext}"
  local lj pj; lj=$(submit "$L" "$body"); pj=$(submit "$P" "$body")
  [[ "$(echo "$lj" | jq 'length')" == "$#" && "$(echo "$pj" | jq 'length')" == "$#" ]] || { bad "$label: submit failed L=$lj P=$pj"; return; }
  local n=$# i lid pid
  for ((i=0; i<n; i++)); do
    lid=$(echo "$lj" | jq -r ".[$i].id"); pid=$(echo "$pj" | jq -r ".[$i].id")
    wait_status "$L" "$lid" complete && wait_status "$P" "$pid" complete || { bad "$label #$i did not complete"; continue; }
    curl -s "$L/api/pq/jobs/$lid" > "$TMPD/l.json"; curl -s "$P/api/pq/jobs/$pid" > "$TMPD/p.json"
    curl -s "$L/api/pq/jobs/$lid/csv" > "$TMPD/l.csv"; curl -s "$P/api/pq/jobs/$pid/csv" > "$TMPD/p.csv"
    if python3 "$HERE/compare_results.py" "$TMPD/l.json" "$TMPD/p.json" "$TMPD/l.csv" "$TMPD/p.csv" "$ext"; then ok "$label output #$i: results match"
    else bad "$label output #$i: results differ"; fi
    # The first output of the synthetic pair is the 270p encode with a known 1.0 s offset.
    if [[ "$label" == synthetic* && $i -eq 0 ]]; then
      off=$(jq -r '.result.alignment.offset_s' "$TMPD/p.json"); st=$(jq -c '[.result.alignment.ref_step,.result.alignment.dis_step]' "$TMPD/p.json")
      ev=$(jq '.result.alignment.events|length' "$TMPD/p.json")
      awk -v o="$off" 'BEGIN{d=o-1.0; if(d<0)d=-d; exit !(d<=0.04)}' && ok "270p offset $off s (1.0 +- 0.04)" || bad "270p offset $off"
      [[ "$st" == "[2,1]" && "$ev" == "0" ]] && ok "steps (2,1), no events" || bad "steps $st events $ev (expected [2,1], 0)"
    fi
  done
}
HERE="$(cd "$(dirname "$0")" && pwd)"; TMPD=$(mktemp -d); trap 'rm -rf "$TMPD"; cleanup' EXIT
compare_pair "synthetic extended" true "$REF" "$OUT1" "$OUT2"
if [[ -n "${REAL_REF:-}" && -n "${REAL_OUT:-}" ]]; then compare_pair "real standard" false "$REAL_REF" "$REAL_OUT"; else echo "SKIP: REAL_REF/REAL_OUT not set (real capture pair)"; fi
# Results are served from the NFS volume and the API sees them across replicas (both replicas answer the same).
pid=$(echo "${PJOBS[0]:-}"); if [[ -n "$pid" ]]; then
  for pod in $(KI get pods -l app.kubernetes.io/component=api -o name); do
    c=$(KI exec "$pod" -- python -c "import json,sys;print(json.load(open('/var/lib/pq-service/results/$pid.result.json'))['compare']['frames'])" 2>/dev/null)
    [[ -n "$c" ]] && ok "$pod reads the result file ($c frames)" || bad "$pod cannot read the result file"
  done
fi
finish
