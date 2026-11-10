#!/usr/bin/env bash
# C4 (G9): health-service D2 at 2,000 and 5,000 pods. Needs A1 + A4 + A6 (the scratch release uses schema hs14scratch of the shared PostgreSQL).
# 1. five kwok fake nodes (5 x 1,100 pods), the bench operator in si-c14-cp, 2 kvsim pods (2,000 simulated sources);
# 2. the scratch release `c14-hs` (deploy/health-service, values deploy/si-loadgen/scratch/hs-values.yaml) rendered with `helm template`, every object labelled streaminsight.io/bench=c14 by
#    deploy/si-loadgen/scratch/label.py (the chart has no common labels, helm 4 post-renderers are plugins), the migrate Job first, the Deployment at 0 replicas;
# 3. the in-cluster driver stage C4: step 2,000 (2,000 CRs on fake nodes) and step 5,000 (+ 3,000 bare kwok pods at 20/s); each step: settle 5 min with c14-hs at 0 (k3s CPU baseline),
#    then c14-hs at 3 replicas for 20 min (LIST pods/nodes/LiveSources every 5 s per replica), then back to 0.
# The database Secret is NOT read here: C14_HS_DB_SECRET names a Secret that the main session created in si-c14-bench (key `uri`, role with CREATE on schema hs14scratch), as for stage T.
#   C14_TAG_HS (health-service image tag), C14_HS_DB_SECRET, C14_ECR_REGISTRY
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve_all A1 A4 A6
: "${C14_TAG_HS:?health-service image tag}" "${C14_HS_DB_SECRET:?name of the Secret with the scratch health role URI (created by the main session, never read here)}"
need_yaml
[ -n "$ECR_REGISTRY" ] || { echo "set C14_ECR_REGISTRY" >&2; exit 2; }
[ "$(guard_state)" = run ] || { echo "guard state is '$(guard_state)': not starting" >&2; exit 2; }
[ "$(K get node c14-kwok-0 -o name 2>/dev/null)" ] || { echo "no fake node: run 40-c2-pilot.sh first" >&2; exit 2; }
prep_cp 5 2 || { bad "prepare the control-plane namespace (5 fake nodes, operator in $NSC, 2 kvsim)"; finish; exit 1; }
LABEL="$ROOT/deploy/si-loadgen/scratch/label.py"
helm template c14-hs "$ROOT/deploy/health-service" -n "$NSB" -f "$ROOT/deploy/si-loadgen/scratch/hs-values.yaml" \
  --set "image.repository=$ECR_REGISTRY/streaminsight/health-service" --set "image.tag=$C14_TAG_HS" --set "database.secretName=$C14_HS_DB_SECRET" > "$LOCAL/hs-rendered.yaml" || { bad "helm template c14-hs"; finish; exit 1; }
python3 "$LABEL" --only-kind Job < "$LOCAL/hs-rendered.yaml" > "$LOCAL/hs-job.yaml" && python3 "$LABEL" --skip-kind Job < "$LOCAL/hs-rendered.yaml" > "$LOCAL/hs-rest.yaml" || { bad "label.py refused the rendered chart"; finish; exit 1; }
KB delete job -l "streaminsight.io/bench=c14,app.kubernetes.io/component=migrate" --ignore-not-found --wait=true >/dev/null 2>&1
KB apply -f "$LOCAL/hs-job.yaml" >/dev/null && KB wait --for=condition=complete job/c14-hs-migrate --timeout=300s >/dev/null && ok "schema hs14scratch migrated" || { bad "health-service migrate Job"; finish; exit 1; }
KB apply -f "$LOCAL/hs-rest.yaml" >/dev/null && ok "scratch c14-hs applied at 0 replicas" || { bad "apply c14-hs"; finish; exit 1; }
[ "$(KB get deploy c14-hs -o jsonpath='{.spec.replicas}')" = 0 ] && ok "c14-hs starts at 0 replicas" || bad "c14-hs replicas are not 0"
run_stage C4 || { bad "driver start"; finish; exit 1; }
wait_stage C4 6600 || echo "(driver for C4 not finished within the wait: the guard and the reaper keep watching)"
JOB="$(KB get job c14-driver-c4 -o json 2>/dev/null)"
[ "$(jq '.status.succeeded//0' <<<"$JOB")" = 1 ] && ok "driver stage C4 passed" || bad "driver stage C4 did not pass (kubectl -n $NSB logs job/c14-driver-c4)"
KB scale deploy c14-hs --replicas=0 >/dev/null 2>&1
fetch_results
python3 "$CDIR/figures.py" G9 "$LOCAL/c14.jsonl" > "$LOCAL/g9.json" 2>/dev/null && gate G9 "$LOCAL/g9.json" || bad "no G9 figures (no collector results)"
finish
