#!/usr/bin/env bash
# Legacy unit test suite inside the image (legacy-core is built FROM si-media-base and contains tests/).
# Runs in the privileged ingest namespace with appArmorProfile Unconfined (APPARMOR_UNCONFINED, default true):
# the containerd default AppArmor profile on Ubuntu 26.04 denies kill()/SIGSTOP between processes in the container, which
# fails 12 receiver/PQ/link tests (PermissionError). Pod is created detached and polled (kubectl run -i --rm hangs on
# the attach race for short pods).
source "$(dirname "$0")/common.sh"
: "${LEGACY_IMAGE:?set LEGACY_IMAGE}"
APPARMOR_UNCONFINED="${APPARMOR_UNCONFINED:-true}"
SC='{}'; [[ "$APPARMOR_UNCONFINED" == "true" ]] && SC='{"appArmorProfile":{"type":"Unconfined"}}'
OVR='{"spec":{"securityContext":'"$SC"',"containers":[{"name":"si-unit","image":"'"$LEGACY_IMAGE"'","workingDir":"/opt/streamscope","command":["python","-m","unittest","discover","-s","tests"],"resources":{"requests":{"cpu":"1","memory":"1Gi"}}}]}}'
K -n "$ING_NS" delete pod si-unit --ignore-not-found --wait=true >/dev/null 2>&1
K -n "$ING_NS" run si-unit --image="$LEGACY_IMAGE" --restart=Never --overrides="$OVR" >/dev/null
for _ in $(seq 180); do
  ph=$(K -n "$ING_NS" get pod si-unit -o jsonpath='{.status.phase}' 2>/dev/null)
  [[ "$ph" == "Succeeded" || "$ph" == "Failed" ]] && break; sleep 5
done
out=$(K -n "$ING_NS" logs si-unit 2>&1)
echo "$out" | grep -E '^(Ran|OK|FAILED|ERROR:|FAIL:)'
K -n "$ING_NS" delete pod si-unit --ignore-not-found --wait=false >/dev/null 2>&1
[[ "$ph" == "Succeeded" ]] && echo "$out" | grep -Eq '^OK' && ok "legacy unit tests pass" || bad "legacy unit tests failed (phase=$ph)"
finish
