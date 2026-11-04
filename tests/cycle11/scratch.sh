#!/usr/bin/env bash
# Scratch helpers (namespace si-c11-scratch, created by the main session). Sourced after common.sh.
R5_URL="http://source-registry-api.$SCR_NS.svc"; G5_URL="http://probe-gateway.$SCR_NS.svc"
scr_registry_up() { # primary-mode registry (G5, G9). extra helm args pass through
  HELM upgrade --install sr-scr "$ROOT/deploy/source-registry" -n "$SCR_NS" \
    --set image.repository="${SR_REPO:-$(sr_image | sed 's/:[^:]*$//')}" --set image.tag="${SR_TAG:-$(sr_image | sed 's/.*://')}" \
    --set config.mode=primary --set config.namespace="$SCR_NS" --set follower.enabled=false --set rbac.write=true --set route.enabled=false \
    --set autoscaling.enabled=false --set api.replicaCount=2 --set api.podDisruptionBudget.enabled=false "$@" --wait --timeout 240s >/dev/null
}
scr_registry_down() { HELM uninstall sr-scr -n "$SCR_NS" >/dev/null 2>&1; }
scr_clean_crs() { KX delete lease source-registry-follower --ignore-not-found >/dev/null 2>&1; KX delete livesource --all --wait=true >/dev/null 2>&1; KX delete secret -l streaminsight.io/component=source-passphrase >/dev/null 2>&1; KX delete secret source-registry-journal --ignore-not-found >/dev/null 2>&1; }
scr_down() {
  scr_registry_down; HELM uninstall pg-scr -n "$SCR_NS" >/dev/null 2>&1
  KX delete pod,deploy,svc,netpol,cm,job,role,rolebinding,sa,lease -l app.kubernetes.io/name=si11-scratch --ignore-not-found >/dev/null 2>&1
  KX delete livesource --all --ignore-not-found >/dev/null 2>&1; KX delete secret -l streaminsight.io/component=source-passphrase --ignore-not-found >/dev/null 2>&1
  KX delete lease --all --ignore-not-found >/dev/null 2>&1; KX delete configmap si11-fake-config --ignore-not-found >/dev/null 2>&1
}
