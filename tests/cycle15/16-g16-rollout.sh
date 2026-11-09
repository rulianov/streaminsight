#!/usr/bin/env bash
# G16 rollout / rollback: a 6 rps in-cluster loop over the four legacy endpoints against the SCRATCH release during `helm upgrade`, `rollout restart` and `helm rollback`: 0 non-2xx.
# (The four legacy endpoints are GETs: /api/health, /api/interfaces, /api/status and, for the audit list, /v1/maintenance/runs; DELETE /api/database is a write and is not looped.)
# Needs HS_IMAGE (the same image; the upgrade changes only a pod annotation so the pods really roll).
source "$(dirname "$0")/common.sh"
: "${HS_IMAGE:?set HS_IMAGE}"
REPO="${HS_IMAGE%:*}"; TAG="${HS_IMAGE##*:}"
echo "== G16"
PATHS=/api/health,/api/interfaces,/api/status,/v1/maintenance/runs
run_load() { drv load base="http://$REL.$SCR.svc" "paths=$PATHS" rps=6 "seconds=$1" workers=8 allow=0; }
echo "-- helm upgrade"
( run_load 120 > "$LOCAL/g16-a.log" 2>&1 ) & L=$!
sleep 5; helm upgrade "$REL" "$ROOT/deploy/health-service" -n "$SCR" -f "$CDIR/scratch-values.yaml" --set "image.repository=$REPO" --set "image.tag=$TAG" --set-string "podAnnotations.rollout=$(date +%s)" --wait --timeout 5m >/dev/null && ok "helm upgrade done"
wait $L; tail -3 "$LOCAL/g16-a.log"; PASS=$((PASS + $(grep -c '^PASS:' "$LOCAL/g16-a.log"))); FAIL=$((FAIL + $(grep -c '^FAIL:' "$LOCAL/g16-a.log")))
echo "-- rollout restart"
( run_load 100 > "$LOCAL/g16-b.log" 2>&1 ) & L=$!
sleep 5; KC rollout restart "deploy/$REL" >/dev/null; KC rollout status "deploy/$REL" --timeout=5m >/dev/null && ok "rollout restart done"
wait $L; tail -3 "$LOCAL/g16-b.log"; PASS=$((PASS + $(grep -c '^PASS:' "$LOCAL/g16-b.log"))); FAIL=$((FAIL + $(grep -c '^FAIL:' "$LOCAL/g16-b.log")))
echo "-- helm rollback"
( run_load 100 > "$LOCAL/g16-c.log" 2>&1 ) & L=$!
sleep 5; helm rollback "$REL" -n "$SCR" --wait --timeout 5m >/dev/null && ok "helm rollback done"
wait $L; tail -3 "$LOCAL/g16-c.log"; PASS=$((PASS + $(grep -c '^PASS:' "$LOCAL/g16-c.log"))); FAIL=$((FAIL + $(grep -c '^FAIL:' "$LOCAL/g16-c.log")))
finish
