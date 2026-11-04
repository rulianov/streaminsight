#!/usr/bin/env bash
# 6.7/6.9 Rolling update, helm rollback and rollout restart under load. A 5 rps loop of GET /api/files plus 5 rps Range downloads through the gateway Service
# (new connection per request) runs during: (1) `rollout restart` while a 2 GiB tus upload is running (it must complete after resuming, byte-exact);
# (2) a helm upgrade (pod-template annotation) and a helm rollback. Gate: 0 non-2xx. Mutates the release (restored).
source "$(dirname "$0")/common.sh"
tools_start || exit 1; media_ensure || exit 1
G="$GSVC"; SIZE=${SIZE:-2147483648}
tag=$(KI get deploy media-catalog-api -o jsonpath='{.spec.template.spec.containers[0].image}'); tag=${tag##*:}
H() { HELM upgrade "$HELM_RELEASE" "$ROOT/deploy/media-catalog" --reset-then-reuse-values --set image.tag="$tag" "$@"; }
rps_start() { KI exec "$TOOLS" -- rm -f /tmp/rps.stop; cat "$CDIR/lib.py" "$CDIR/rpsloop.py" | KI exec -i "$TOOLS" -- sh -c 'cat > /tmp/rpsrun.py'
  KI exec "$TOOLS" -- sh -c "nohup python /tmp/rpsrun.py $G $CAPS/si5-$RUN-c1.ts 5 > /tmp/rps.out 2>&1 &"; }
rps_stop() { KI exec "$TOOLS" -- touch /tmp/rps.stop; sleep 12; cat "$CDIR/lib.py" "$CDIR/rps_summary.py" | KI exec -i "$TOOLS" -- python -; }
# ---- (1) rollout restart during a 2 GiB tus upload ----
cat "$CDIR/lib.py" "$CDIR/tus_client.py" | KI exec -i "$TOOLS" -- sh -c 'cat > /tmp/tusrun2.py'
KI exec "$TOOLS" -- sh -c "rm -f /tmp/tus2.log; nohup python /tmp/tusrun2.py http://media-catalog-api.$ING_NS.svc.cluster.local $SIZE si5-seed-rr si5-tus-rr.ts 134217728 false > /tmp/tus2.log 2>&1 &"
for i in $(seq 120); do kx "$TOOLS" -- grep -q "PATCH start 2" /tmp/tus2.log 2>/dev/null && break; sleep 2; done
rps_start; sleep 5
echo "  [$(date +%T)] kubectl rollout restart (upload at $(kx "$TOOLS" -- sh -c "grep 'PATCH start' /tmp/tus2.log | tail -1 | awk '{print \$4}'") bytes)"
KI rollout restart deploy/media-catalog-api >/dev/null; KI rollout status deploy/media-catalog-api --timeout=400s | tail -1
for i in $(seq 200); do kx "$TOOLS" -- grep -q VERIFY /tmp/tus2.log && break; sleep 3; done
ver=$(kx "$TOOLS" -- grep VERIFY /tmp/tus2.log); [[ "$ver" == *EQUAL* ]] && ok "2 GiB tus upload survived the rollout restart; sha256 of the stored file equals the client's" || bad "upload verify: $ver"
echo "  client errors/resumes:"; kx "$TOOLS" -- sh -c "grep 'ERR\|RESUME\|CONFLICT' /tmp/tus2.log | cut -c1-160" | sed 's/^/    /'
out=$(rps_stop); echo "$out" | sed 's/^/  /'; read -r _ total badn < <(echo "$out" | grep ^SUMMARY); (( total > 100 && badn == 0 )) && ok "rollout restart: 0 non-2xx in $total requests (5 rps list + 5 rps Range)" || bad "rollout restart: $badn non-2xx of $total"
# ---- (2) helm upgrade + rollback under load ----
rps_start; sleep 3
prev=$(HELM history "$HELM_RELEASE" -o json | python3 -c 'import sys,json; print(json.load(sys.stdin)[-1]["revision"])')
H --set-string podAnnotations.rollout="rb-$(date +%s)" --wait --timeout 300s >/dev/null && ok "helm upgrade to revision $((prev+1)) (rolling update under load)" || bad "helm upgrade failed"
sleep 3; t0=$(date +%s)
HELM rollback "$HELM_RELEASE" "$prev" --wait --timeout 300s >/dev/null && ok "helm rollback to revision $prev ($(( $(date +%s) - t0 )) s)" || bad "helm rollback failed"
sleep 3
out=$(rps_stop); echo "$out" | sed 's/^/  /'; read -r _ total badn < <(echo "$out" | grep ^SUMMARY); (( total > 100 && badn == 0 )) && ok "helm upgrade + rollback: 0 non-2xx in $total requests" || bad "upgrade/rollback: $badn non-2xx of $total"
KI rollout status deploy/media-catalog-api --timeout=200s >/dev/null && ok "deployment ready after the rollback" || bad "deployment not ready"
[[ "$(KI get deploy media-catalog-api -o jsonpath='{.spec.template.spec.containers[0].image}')" == *"$tag" ]] && ok "same image after the rollback ($tag)" || bad "image changed"
n=$(KI get pods -l "$SEL_CAT" --no-headers | grep -vc Running); [[ "$n" == 0 ]] && ok "all catalog pods Running" || bad "$n pods not Running"
echo "  restarts: $(KI get pods -l "$SEL_CAT" -o jsonpath='{range .items[*]}{.status.containerStatuses[0].restartCount}{" "}{end}')"
echo "  helm history: $(HELM history "$HELM_RELEASE" -o json | python3 -c 'import sys,json; print(", ".join("%s:%s"%(r["revision"],r["status"]) for r in json.load(sys.stdin)[-4:]))')"
KI get pdb media-catalog-api --no-headers | sed 's/^/  PDB: /'
echo "$(KI exec "$TOOLS" -- sh -c 'grep PATCH /tmp/tus2.log | grep -c end') PATCHes"; p=$(kx "$TOOLS" -- sh -c "grep ' DONE ' /tmp/tus2.log | awk '{print \$3}'"); [[ -n "$p" ]] && track_file "$p"
finish
