#!/usr/bin/env bash
# 7.5 Progress, queue and scaling 0 -> 1 -> 0:
#  (a) idle: no worker Job/pod; (b) one POST starts a worker within 30 s and 0 pods remain within 60 s after completion;
#  (c) progress polling shape on a 3xS1 long analysis (PROGF): GET /api/analyses every 1 s through P and through the gateway: status running,
#      progress from 0.0, non-decreasing, > 5 distinct values, then complete WITHOUT a progress key; throughput recorded;
#  (d) 10 POSTs in a burst: 202 each with distinct increasing ids, no queue-full error on P (nor on L), never more than 4 workers at once,
#      waiting rows are shown as running / 0.0, all complete, workers back to 0. Peak CPU/memory per worker pod sampled with `kubectl top`.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
sampler() { # <outfile> : every 1 s "epoch live_pods active_jobs"
  ( while :; do echo "$(date +%s) $(live_worker_pods | grep -c .) $(active_jobs)"; sleep 1; done ) > "$1" 2>/dev/null & SAMPLER_PID=$!; disown $! 2>/dev/null
}
top_sampler() { TOP_PID=$(pod_sampler "$1" app.kubernetes.io/component=worker,app.kubernetes.io/name=ts-analysis 1); }
wait_idle 120 && ok "(a) idle: no worker pod (0 Jobs running)" || bad "(a) worker pods exist while idle: $(live_worker_pods | tr '\n' ' ')"
[[ "$(active_rows)" == 0 ]] && ok "(a) no queued/running rows" || bad "(a) active rows: $(active_rows)"
# ---- (b) one POST: 0 -> 1 -> 0 ----
t0=$(now_s); id=$(analyze P "$S1"); seen=""
for ((i=0; i<120; i++)); do [[ -n "$(live_worker_pods)" ]] && { seen=$(now_s); break; }; sleep 0.5; done
[[ -n "$seen" ]] && awk -v a="$t0" -v b="$seen" 'BEGIN{exit !(b-a<=30)}' && ok "(b) worker pod appeared $(awk -v a="$t0" -v b="$seen" 'BEGIN{printf "%.1f", b-a}') s after the POST (<= 30 s)" || bad "(b) no worker within 30 s"
wait_analysis P "$id"; tdone=$(now_s)
echo "  (b) POST to complete: $(awk -v a="$t0" -v b="$tdone" 'BEGIN{printf "%.1f", b-a}') s (monolith ~2 s for S1; includes KEDA poll + pod start)"
gone=""; for ((i=0; i<150; i++)); do [[ -z "$(live_worker_pods)" ]] && { gone=$(now_s); break; }; sleep 0.5; done
[[ -n "$gone" ]] && awk -v a="$tdone" -v b="$gone" 'BEGIN{exit !(b-a<=60)}' && ok "(b) 0 worker pods $(awk -v a="$tdone" -v b="$gone" 'BEGIN{printf "%.1f", b-a}') s after completion (<= 60 s)" || bad "(b) worker pod still there 60 s after completion"
# ---- (c) progress ----
sz=$(KI exec deploy/legacy-core -c legacy-core -- stat -c %s "$PROGF")
SAMP="$W/prog.samples"; : > "$SAMP"; top_sampler "$W/top.c"
id=$(analyze P "$PROGF"); ts0=$(now_s)
for ((i=0; i<400; i++)); do
  now=$(now_s); row=$(curl -s --max-time 10 "$P/api/analyses?limit=3" | jq -c --argjson i "$id" '.[]|select(.id==$i)|[.status,.progress]'); grow=$(curl -s --max-time 10 "$G/api/analyses?limit=3" | jq -c --argjson i "$id" '.[]|select(.id==$i)|[.status,(.progress//null),(has("progress"))]')
  echo "$now $row $grow" >> "$SAMP"
  [[ "$row" == '["complete",'* ]] && break; [[ "$row" == '["failed",'* ]] && break; sleep 1
done
kill $TOP_PID 2>/dev/null; tdone=$(now_s); dur=$(awk -v a="$ts0" -v b="$tdone" 'BEGIN{printf "%.1f", b-a}')
python3 - "$SAMP" <<'PY'
import json, sys
rows = []
for line in open(sys.argv[1]):
    t, rest = line.split(" ", 1)
    p, g = rest.strip().split(" ", 1) if rest.count("]") > 1 else (rest.strip(), "")
    rows.append((float(t), json.loads(p) if p else None, json.loads(g) if g else None))
prog = [(t, r) for t, r, g in rows if r and r[0] == "running"]
vals = [r[1] for t, r in prog]
last = rows[-1][1]
print("  progress samples:", len(prog), "running polls; first", vals[:3], "last", vals[-3:], "distinct", len(set(vals)), "final", last)
checks = {
    "starts at 0.0": bool(vals) and vals[0] == 0.0,
    "non-decreasing": all(b >= a for a, b in zip(vals, vals[1:])),
    ">5 distinct values": len(set(vals)) > 5,
    "ends complete": bool(last) and last[0] == "complete",
    "final has no progress": bool(last) and last[1] is None,
    "all values within 0..1": all(0.0 <= v <= 1.0 for v in vals),
}
gw = [g for t, r, g in rows if g]
checks["gateway list shows the same running/progress rows"] = any(g[0] == "running" and g[2] for g in gw) and gw[-1][0] == "complete" and gw[-1][2] is False
for k, v in checks.items():
    print(("PASS" if v else "FAIL") + ": (c) progress: " + k)
sys.exit(0 if all(checks.values()) else 1)
PY
rc=$?; (( rc == 0 )) && PASS=$((PASS+6)) || FAIL=$((FAIL+1))
echo "  (c) $PROGF: $(awk -v s=$sz 'BEGIN{printf "%.0f MB", s/1048576}') analysed in $dur s end to end = $(awk -v s=$sz -v d=$dur 'BEGIN{printf "%.1f MB/s", s/1048576/d}') (monolith on the same file: see 12-resources for the L run)"
[[ "$(analysis_doc P "$id" | jq -r .status)" == complete ]] && ok "(c) long analysis complete" || bad "(c) long analysis not complete"
echo "  (c) worker pod resources (cgroup samples every ~1 s, request 1 CPU / 1Gi, limit 4Gi):"; sample_peaks "$W/top.c" | grep -v '^ALL' | head -3
read -r _ pm pc < <(sample_peaks "$W/top.c" | grep '^ALL'); echo "RESOURCES long-analysis: peak memory ${pm} MiB, peak cpu ${pc} cores"
wait_idle 90 >/dev/null
# ---- (d) burst of 10 ----
SAMP2="$W/burst.samples"; sampler "$SAMP2"; top_sampler "$W/top.d"
ids=(); lids=(); bad_post=0; t0=$(now_s)
for f in $BURST; do
  out=$(curl -s -o "$W/post.body" -w '%{http_code}' --max-time 30 -X POST -H 'Content-Type: application/json' -d "{\"path\":\"$f\"}" "$P/api/analyze"); i=$(jq -r '.analysis_id // empty' "$W/post.body")
  [[ "$out" == 202 && -n "$i" ]] && { ids+=("$i"); track P "$i"; } || { bad_post=$((bad_post+1)); echo "  POST -> $out $(cat "$W/post.body")"; }
done
echo "  10 POSTs took $(awk -v a="$t0" -v b="$(now_s)" 'BEGIN{printf "%.2f", b-a}') s; ids ${ids[*]}"
(( bad_post == 0 && ${#ids[@]} == 10 )) && ok "(d) 10 POSTs: all 202 with an analysis_id (no queue-full error)" || bad "(d) $bad_post POSTs refused"
[[ "$(printf '%s\n' "${ids[@]}" | sort -n | uniq | wc -l | tr -d ' ')" == 10 && "$(printf '%s\n' "${ids[@]}" | sort -n | tr '\n' ' ')" == "${ids[*]} " ]] && ok "(d) ids distinct and increasing" || bad "(d) ids: ${ids[*]}"
sleep 1; lst=$(curl -s "$P/api/analyses?limit=50" | jq -c --argjson ids "$(printf '%s\n' "${ids[@]}" | jq -s .)" '[.[]|select(.id as $i|$ids|index($i))]')
nrun=$(echo "$lst" | jq '[.[]|select(.status=="running")]|length'); nzero=$(echo "$lst" | jq '[.[]|select(.status=="running" and .progress==0)]|length'); nother=$(echo "$lst" | jq '[.[]|select(.status!="running" and .status!="complete")]|length')
echo "  right after the burst: $nrun running, $nzero of them at 0.0, $nother with another status"
(( nother == 0 && nzero >= 4 )) && ok "(d) waiting rows are shown as running with progress 0.0 ($nzero at 0.0)" || bad "(d) list shows: $(echo "$lst" | jq -c '[.[]|[.id,.status,.progress]]')"
echo "$lst" | jq -e 'all(.[]; .status!="queued")' >/dev/null && ok "(d) the internal status 'queued' is never exposed" || bad "(d) queued exposed"
for i in "${ids[@]}"; do wait_analysis P "$i" 400 || bad "(d) analysis $i did not complete"; done; tend=$(now_s)
echo "  (d) all 10 complete after $(awk -v a="$t0" -v b="$tend" 'BEGIN{printf "%.1f", b-a}') s"
kill $SAMPLER_PID $TOP_PID 2>/dev/null; SAMPLER_PID=""
[[ "$(for i in "${ids[@]}"; do analysis_doc P "$i" | jq -r .status; done | sort -u | tr '\n' ' ')" == "complete " ]] && ok "(d) all 10 analyses complete" || bad "(d) not all complete"
mx=$(awk '{if($2>m)m=$2} END{print m+0}' "$SAMP2"); mj=$(awk '{if($3>m)m=$3} END{print m+0}' "$SAMP2")
echo "  max concurrent worker pods $mx, max active Jobs $mj (maxReplicaCount 4)"
(( mx >= 2 && mx <= 4 && mj <= 4 )) && ok "(d) never more than 4 workers at once (peak $mx pods, $mj active Jobs)" || bad "(d) peak workers $mx / jobs $mj"
[[ -s "$W/top.d" ]] && { read -r _ pm pc < <(sample_peaks "$W/top.d" | grep '^ALL'); echo "RESOURCES burst-of-10: peak memory per worker ${pm} MiB, peak cpu per worker ${pc} cores"; } || echo "  (burst workers live 3-5 s: no cgroup sample was taken; 12-resources-hpa.sh measures the per-job peaks)"
wait_idle 120 && ok "(d) workers back to 0 after the burst" || bad "(d) workers still present"
# same burst against the monolith: no queue-full there either (3 POSTs, analysed in its own threads)
lok=0; for f in $BURST; do c=$(curl -s -o "$W/l.body" -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d "{\"path\":\"$f\"}" "$L/api/analyze"); li=$(jq -r '.analysis_id // empty' "$W/l.body"); [[ "$c" == 202 && -n "$li" ]] && { track L "$li"; lok=$((lok+1)); }; done
(( lok == 10 )) && ok "(d) the monolith accepted 10 POSTs as well (no queue limit on L)" || bad "(d) L accepted $lok of 10"
for i in $(awk '$1=="L"{print $2}' "$TRACK_FILE"); do wait_analysis L "$i" 300 >/dev/null; done
finish
