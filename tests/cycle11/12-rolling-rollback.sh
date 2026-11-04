#!/usr/bin/env bash
# G11: rolling update (helm upgrade to a new tag), helm rollback, rollout restart of BOTH services under a bounded in-cluster GET loop (6 rps:
# R export xlsx, R /v1/sources, G thumbnail): 0 non-2xx. NEW_TAG (default 1.0.2-d3772f8) is the source-registry tag to roll to; the rollback goes back to the
# previous revision (1.0.1) and the script ends on NEW_TAG again. Routes stay OFF (the route toggle is script 13).
source "$(dirname "$0")/common.sh"
NEW_TAG="${NEW_TAG:-1.0.2-d3772f8}"
tools_up || { bad "tools pod"; finish; exit 1; }
phase() { # phase <name> <seconds> <command...>
  local n="$1" secs="$2"; shift 2
  bg_start "$n" d_load.py "$secs" 6 "$n" reg,src,thumb
  sleep 8
  "$@"; local rc=$?
  bg_wait "$n" $((secs + 60)) || bad "$n load did not finish"
  (( rc == 0 )) && ok "$n: operation succeeded" || bad "$n: operation failed (rc $rc)"
  KS exec si11-drv -- python -I /work/d_loadres.py "$n" "$n" 2>&1 | grep -v '^--' | { PASSL=$(cat); printf '%s\n' "$PASSL" | grep -v '^PASS:\|^FAIL:'; PASS=$((PASS + $(printf '%s\n' "$PASSL" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$PASSL" | grep -c '^FAIL:'))); printf '%s\n' "$PASSL" | grep '^PASS:\|^FAIL:'; echo "$PASS $FAIL" > /private/tmp/claude-501/si11-pf; }
  read -r PASS FAIL < /private/tmp/claude-501/si11-pf
}
cur_tag() { KS get deploy source-registry-api -o jsonpath='{.spec.template.spec.containers[0].image}' | sed 's/.*://'; }
fol_tag() { KI get deploy source-registry-follower -o jsonpath='{.spec.template.spec.containers[0].image}' | sed 's/.*://'; }
old_tag=$(cur_tag); info() { echo "  $*"; }; info "current tag $old_tag, rolling to $NEW_TAG"
# 1. source-registry: helm upgrade
up_sr() { sr_set --set image.tag="$NEW_TAG" --wait --timeout 300s; }
if [[ "$old_tag" != "$NEW_TAG" ]]; then phase sr-upgrade 90 up_sr; fi
check "api and follower run $NEW_TAG" test "$(cur_tag)" = "$NEW_TAG" -a "$(fol_tag)" = "$NEW_TAG"
# 2. source-registry: rollout restart (api only, tag unchanged)
rr_sr() { KS rollout restart deploy/source-registry-api >/dev/null && KS rollout status deploy/source-registry-api --timeout=300s >/dev/null; }
phase sr-rollout-restart 80 rr_sr
# 3. helm rollback of source-registry to the previous revision, then forward again
prev=$(HELM -n "$STG_NS" history "$SR_REL" -o json | jq -r 'map(select(.status=="deployed" or .status=="superseded"))|sort_by(.revision)|.[-2].revision')
info "rolling back to revision $prev"
rb_sr() { HELM rollback "$SR_REL" "$prev" -n "$STG_NS" --wait --timeout 300s >/dev/null; }
phase sr-rollback 90 rb_sr
info "after rollback api tag $(cur_tag), follower tag $(fol_tag)"
check "rollback restored the earlier tag ($old_tag)" test "$(cur_tag)" = "$old_tag"
phase sr-forward 90 up_sr
check "final: api and follower run $NEW_TAG" test "$(cur_tag)" = "$NEW_TAG" -a "$(fol_tag)" = "$NEW_TAG"
# 4. probe-gateway: rollout restart, helm upgrade with a pod annotation (new revision, same image), helm rollback
rr_pg() { KS rollout restart deploy/probe-gateway >/dev/null && KS rollout status deploy/probe-gateway --timeout=300s >/dev/null; }
phase pg-rollout-restart 80 rr_pg
up_pg() { pg_set --set-string podAnnotations.rollout="$(date +%s)" --wait --timeout 300s; }
phase pg-upgrade 80 up_pg
pprev=$(HELM -n "$STG_NS" history "$PG_REL" -o json | jq -r 'map(select(.status=="deployed" or .status=="superseded"))|sort_by(.revision)|.[-2].revision')
rb_pg() { HELM rollback "$PG_REL" "$pprev" -n "$STG_NS" --wait --timeout 300s >/dev/null; }
phase pg-rollback 80 rb_pg
# 5. all healthy afterwards
sleep 5
check "pods ready: api $(KS get deploy source-registry-api -o jsonpath='{.status.readyReplicas}')/2, gateway $(KS get deploy probe-gateway -o jsonpath='{.status.readyReplicas}')/2" \
  test "$(KS get deploy source-registry-api -o jsonpath='{.status.readyReplicas}')" = 2 -a "$(KS get deploy probe-gateway -o jsonpath='{.status.readyReplicas}')" = 2
check "mirror state healthy after the roll (13 sources, no errors)" bash -c "kubectl --kubeconfig=$KUBECONFIG -n $STG_NS exec si11-drv -- python -I -c \"
import urllib.request as u,json;d=json.load(u.urlopen('$R_URL/v1/sources/-/mirror'));assert d['sources']==13 and not d['errors'] and d['informer_synced'],d\""
finish
