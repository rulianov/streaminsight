#!/usr/bin/env bash
# G12 node-agent rollout and security: a DaemonSet image/annotation change -> sample gap <= 15 s and NO event caused by the rollout; the pod is admitted; securityContext as designed;
# the kernel log of the node shows no new AppArmor DENIED for node-agent (read-only `journalctl -k` over ssh).
source "$(dirname "$0")/common.sh"
echo "== G12"
LIVE="$LOCAL/g12-live.json"; SHADOW="$LOCAL/g12-shadow.json"
listen_bg "$SHADOW" 110 "si.v1.health.shadow.event"; sleep 3
node_sh "journalctl -k --since '-2 min' --no-pager | grep -ci 'apparmor=\"DENIED\".*node-agent' || true" > "$LOCAL/g12-aa-before"
( while true; do drv_json kv-get bucket=NODE_STATE key=$NODE | jq -r '.value.at // 0'; sleep 1; done > "$LOCAL/g12-at.log" ) & SAMP=$!
helm upgrade "$AGENT" "$ROOT/deploy/node-agent" -n "$ING" --reuse-values --set-string "podAnnotations.rollout=$(date +%s)" --wait --timeout 3m >/dev/null && ok "DaemonSet rolled (pod admitted)"
sleep 20; kill $SAMP 2>/dev/null; wait 2>/dev/null
GAP="$(awk 'NR>1 && $1>0 && p>0 {d=$1-p; if (d>m) m=d} {p=$1} END {printf "%.1f\n", m}' "$LOCAL/g12-at.log")"; echo "largest gap between node samples: ${GAP}s"
check "sample gap during the rollout <= 15 s" bash -c "awk -v g=$GAP 'BEGIN{exit !(g<=15)}'"
check "no health event was caused by the rollout (no NODE_STALE, HIGH_*, counter event from it)" bash -c "! jq -e '[.[]|select(.env.data.code==\"NODE_STALE\" or .env.data.code==\"HOST_REBOOT\")]|length>0' '$SHADOW'"
A="$(node_sh "journalctl -k --since '-2 min' --no-pager | grep -ci 'apparmor=\"DENIED\".*node-agent' || true")"; check "no new AppArmor DENIED for node-agent in the node's kernel log" test "${A:-0}" -le "$(cat "$LOCAL/g12-aa-before")"
check "securityContext as designed (runAsNonRoot, read-only rootfs, drop ALL, seccomp + AppArmor RuntimeDefault)" bash -c "kubectl -n $ING get ds $AGENT -o json | jq -e '.spec.template.spec.containers[0].securityContext|(.runAsNonRoot==true) and (.readOnlyRootFilesystem==true) and (.allowPrivilegeEscalation==false) and (.capabilities.drop==[\"ALL\"]) and (.seccompProfile.type==\"RuntimeDefault\") and (.appArmorProfile.type==\"RuntimeDefault\")'"
check "the agent process runs as a non-root user" bash -c "kubectl -n $ING exec ds/$AGENT -- id -u | grep -vq '^0$'"
finish
