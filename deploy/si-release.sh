#!/usr/bin/env bash
# One-command install / upgrade of the StreamInsight application layer from a container registry (public Docker Hub images by default).
# Prerequisite for `install`: the platform (deploy/platform/install.sh: namespaces, CRDs, Gateway, PostgreSQL, NATS, KEDA) is in place.
# Nothing here is written to disk except the Helm releases; no credential is printed or stored in the repository.
#
#   export KUBECONFIG=<path>                       # a file you can read; never printed
#   deploy/si-release.sh [--dry-run] <command> [release ...]
#
# Commands
#   plan                 print every command of `install` without running anything (same as --dry-run install)
#   pull-secret          private ECR registries only: create/refresh Secret `ecr-pull` in the two application namespaces (token lasts 12 h)
#   media-storage        create PVC `si-media` + Job `si-media-init` (must finish before the first service that mounts si-media)
#   install [release..]  first install in dependency order (db-init, routes OFF); default: all releases
#   upgrade [release..]  helm upgrade --reset-then-reuse-values to the tags of the manifest; default: all except the 5 legacy-bridge
#   Optional releases (share-service, the read-only page, 2.5.0+) are installed only when named:
#                        MANIFEST=deploy/release/release-<version>.env deploy/si-release.sh install share-service
#   status               desired tag (manifest) vs running tag, per release
#
# Settings (environment variables)
#   PROFILE=legacy-free|strangler              legacy-free (default, release 2.10.0): NO legacy-core, NO bridges; every route ON, source-registry primary,
#                                              probes record (record=probe), media-ingest and report-service included.
#                                              strangler (release 1.4, migration only): legacy-core + 5 bridges, routes OFF. Its legacy-core and
#                                              legacy-bridge images are NOT public: set SI_REGISTRY to a registry that has them.
#   MANIFEST=deploy/release/release-2.10.0.env  tags of the release (strangler: deploy/release/release-1.4.env). Product version 2.x: release-<version>.env;
#                                              name releases after `upgrade` to move single services, `helm rollback <release>` to go back
#   SI_REGISTRY=<prefix>                       where the images are. A prefix ending in "-" or "/" is joined directly to the image name, else with "/".
#                                              Default: REG_DEFAULT of the manifest (release 2.10.0: docker.io/rulianov/streaminsight-). REG= is accepted too.
#   SITE_DIR=<dir>                             site values files (-f). Default: ./site if it exists (git-ignored copy), else deploy/site (placeholders).
#                                              `install` refuses values that still contain documentation addresses (SITE_PLACEHOLDERS_OK=1 overrides).
#   PULL_SECRET=<name>                         imagePullSecret added to every release. Default: ecr-pull for an ECR registry, else none ("").
#   RWX_CLASS=nfs                              ReadWriteMany StorageClass (si-media, pq results, media-batch data, media-inspector cache)
#   REPORT_CLASS=$RWX_CLASS                    class of report-service's 5Gi RWX claim `report-service-files` (namespace streaminsight-staging: a static PV for it needs claimRef there)
#   FAST_CLASS=local-path                      fast ReadWriteOnce class for legacy-core's SQLite volume (never NFS)
#   SI_MEDIA_SIZE=500Gi  SI_MEDIA_VOLUME=      size of si-media; SI_MEDIA_VOLUME=<pv name> binds it to that existing PV (docs/install-guide-k8s.md section 3.4)
#   APPARMOR_UNCONFINED=true                   k3s on Ubuntu 26.04 value; false on clusters without the containerd AppArmor denial
#   AWS_REGION=us-east-1  ECR_REGISTRY=<host>  used by pull-secret only
set -euo pipefail
cd "$(dirname "$0")/.."
: "${KUBECONFIG:?export KUBECONFIG=<path to the kubeconfig> first}"
DRY=0; [[ "${1:-}" == "--dry-run" ]] && { DRY=1; shift; }
CMD="${1:-}"; shift || true
PROFILE="${PROFILE:-legacy-free}"
case "$PROFILE" in strangler) MANIFEST="${MANIFEST:-deploy/release/release-1.4.env}";; legacy-free) MANIFEST="${MANIFEST:-deploy/release/release-2.10.0.env}";;
  *) echo "PROFILE must be strangler or legacy-free" >&2; exit 2;; esac
# shellcheck disable=SC1090
source "$MANIFEST"
REG="${SI_REGISTRY:-${REG:-$REG_DEFAULT}}"; ECR_REGISTRY="${ECR_REGISTRY:-${REG%%/*}}"; AWS_REGION="${AWS_REGION:-us-east-1}"
IS_ECR=0; [[ "$ECR_REGISTRY" == *.dkr.ecr.*.amazonaws.com ]] && IS_ECR=1
if ((IS_ECR)); then PULL_SECRET="${PULL_SECRET-ecr-pull}"; else PULL_SECRET="${PULL_SECRET-}"; fi
if [[ -z "${SITE_DIR:-}" ]]; then if [[ -d site ]]; then SITE_DIR=site; else SITE_DIR=deploy/site; fi; fi
RWX_CLASS="${RWX_CLASS:-nfs}"; REPORT_CLASS="${REPORT_CLASS:-$RWX_CLASS}"; FAST_CLASS="${FAST_CLASS:-local-path}"
SI_MEDIA_SIZE="${SI_MEDIA_SIZE:-500Gi}"; SI_MEDIA_VOLUME="${SI_MEDIA_VOLUME:-}"
APPARMOR_UNCONFINED="${APPARMOR_UNCONFINED:-true}"
STG=streaminsight-staging; ING=streaminsight-ingest
H=(helm --kubeconfig "$KUBECONFIG"); K=(kubectl --kubeconfig "$KUBECONFIG")

run() { if ((DRY)); then printf '+'; printf ' %q' "$@"; echo; else "$@"; fi; }
tag_of() { local v="TAG_${1//-/_}"; echo "${!v:?no tag for $1 in $MANIFEST}"; }
image_of() { case "$REG" in *-|*/) echo "$REG$1";; *) echo "$REG/$1";; esac; }
# 2.4.0: the quiet times of the picture and sound checks use the server time zone of the site (notification-service)
site_zone() { sed -n 's/^[[:space:]]*serverTimezone:[[:space:]]*\([A-Za-z0-9_+\/-]*\).*/\1/p' "$SITE_DIR/notification-service.values.yaml" 2>/dev/null | head -1; }

# release | chart dir | namespace | image repository | db-init (y/n) | extra helm args (install only, space separated)
# Order = dependency order of docs/install-guide-k8s.md section 6 (history: archive/cycles-0-25:docs/deployment-guide.md 5.7-5.13). Routes stay OFF unless the profile enables them.
TABLE=(
"legacy-core|legacy-core|$ING|legacy-core|n|--set media.claimName=si-media --set persistence.storageClassName=$FAST_CLASS"
"web-ui|web-ui|$STG|web-ui|n|--set route.enabled=false"
"pq-service|pq-service|$ING|pq-service|y|--set legacy.claimName=si-media --set route.enabled=false --set results.storageClassName=$RWX_CLASS"
"media-batch|media-batch|$ING|media-batch|y|--set legacy.claimName=si-media --set route.enabled=false --set data.storageClassName=$RWX_CLASS"
"media-inspector|media-inspector|$ING|media-inspector|y|--set legacy.claimName=si-media --set route.enabled=false --set data.storageClassName=$RWX_CLASS"
"media-catalog|media-catalog|$ING|media-catalog|y|--set route.enabled=false"
"ts-analysis|ts-analysis|$ING|ts-analysis|y|--set legacy.claimName=si-media --set route.enabled=false --set dbRoute.enabled=false"
"alarm-service|alarm-service|$STG|alarm-service|y|--set route.enabled=false"
"legacy-bridge|legacy-bridge|$ING|legacy-bridge|n|"
"scte35-service|scte35-service|$STG|scte35-service|y|--set route.enabled=false"
"legacy-bridge-scte35|legacy-bridge|$ING|legacy-bridge|n|--set nameOverride=legacy-bridge-scte35 --set config.tables=scte35 --set config.resyncSubject=si.v1.legacy.bridge.resync.scte35"
"metrics-service|metrics-service|$STG|metrics-service|y|--set route.enabled=false"
"legacy-bridge-metrics|legacy-bridge|$ING|legacy-bridge|n|--set nameOverride=legacy-bridge-metrics --set config.tables=metrics\\,pid_metrics\\,srt_metrics --set config.resyncSubject=si.v1.legacy.bridge.resync.metrics"
"source-registry|source-registry|$STG|source-registry|n|--set route.enabled=false"
"probe-gateway|probe-gateway|$STG|probe-gateway|n|--set route.enabled=false"
"probe-worker|probe-worker|$ING|probe-worker|n|--set appArmorUnconfined=$APPARMOR_UNCONFINED"
"source-controller|source-controller|$STG|source-controller|n|--set replicaCount=2"
"notification-service|notification-service|$STG|notification-service|y|-f $SITE_DIR/notification-service.values.yaml"
"legacy-bridge-status|legacy-bridge|$ING|legacy-bridge|n|-f deploy/legacy-bridge/values-status.yaml"
"legacy-bridge-events|legacy-bridge|$ING|legacy-bridge|n|-f deploy/legacy-bridge/values-events.yaml"
"node-agent|node-agent|$ING|node-agent|n|-f $SITE_DIR/node-agent.values.yaml"
"health-service|health-service|$ING|health-service|y|-f $SITE_DIR/health-service.values.yaml"
)
if [[ "$PROFILE" == legacy-free ]]; then
# Cycle 16 (docs/design/cycle16-legacy-retirement.md 1.1): D1/D2 not installed; D3,D6-D15,D22 values below. Routes ON: there is no other upstream.
HIST="http://metrics-service-api.$STG.svc.cluster.local"; NOLEG='--set-string config.legacyUrl= --set config.legacyFallback=false --set config.antiEntropySeconds=0'
TABLE=(
"web-ui|web-ui|$STG|web-ui|n|--set route.enabled=true"
"pq-service|pq-service|$ING|pq-service|y|--set legacy.claimName=si-media --set route.enabled=true --set results.storageClassName=$RWX_CLASS"
"media-batch|media-batch|$ING|media-batch|y|--set legacy.claimName=si-media --set route.enabled=true --set data.storageClassName=$RWX_CLASS"
"media-inspector|media-inspector|$ING|media-inspector|y|--set legacy.claimName=si-media --set route.enabled=true --set data.storageClassName=$RWX_CLASS"
"media-catalog|media-catalog|$ING|media-catalog|y|--set route.enabled=true --set-string config.legacyUrl="
"ts-analysis|ts-analysis|$ING|ts-analysis|y|--set legacy.claimName=si-media --set route.enabled=true --set dbRoute.enabled=false --set-string config.legacyUrl="
"alarm-service|alarm-service|$STG|alarm-service|y|--set route.enabled=true $NOLEG --set config.publishRecorded=true"
"scte35-service|scte35-service|$STG|scte35-service|y|--set route.enabled=true $NOLEG"
"metrics-service|metrics-service|$STG|metrics-service|y|--set route.enabled=true $NOLEG"
"source-registry|source-registry|$STG|source-registry|n|--set route.enabled=true --set config.mode=primary --set follower.enabled=false --set rbac.write=true --set-string config.legacyUrl="
"probe-gateway|probe-gateway|$STG|probe-gateway|n|--set route.enabled=true --set-string config.legacyUrl= --set config.historyUrl=$HIST"
"probe-worker|probe-worker|$ING|probe-worker|n|--set appArmorUnconfined=$APPARMOR_UNCONFINED"
"source-controller|source-controller|$STG|source-controller|n|--set replicaCount=2 --set config.shadowDefault=false"
"notification-service|notification-service|$STG|notification-service|y|-f $SITE_DIR/notification-service.values.yaml --set route.enabled=true --set config.agentVersion=$APP_VERSION"
"node-agent|node-agent|$ING|node-agent|n|-f $SITE_DIR/node-agent.values.yaml"
"health-service|health-service|$ING|health-service|y|-f $SITE_DIR/health-service.values.yaml --set route.enabled=true --set dbRoute.enabled=true --set config.eventSubject=live"
"media-ingest|media-ingest|$ING|media-ingest|y|-f $SITE_DIR/media-ingest.values.yaml --set route.enabled=true"
"report-service|report-service|$STG|report-service|y|--set route.enabled=true --set files.storageClassName=$REPORT_CLASS"
"share-service|share-service|$STG|share-service|n|--set management.route.enabled=true"
)
fi
OPTIONAL=" share-service "   # the read-only page: installed only when named; `upgrade` without names moves it only where installed
SOAKED=" legacy-bridge legacy-bridge-scte35 legacy-bridge-metrics legacy-bridge-events legacy-bridge-status "

wanted() { local r="$1"; shift; (($# == 0)) && return 0; local x; for x in "$@"; do [[ "$x" == "$r" ]] && return 0; done; return 1; }

each() { # each <mode> [release...]
  local mode="$1"; shift
  local row rel chart ns img db extra tag secret=() args
  for row in "${TABLE[@]}"; do
    IFS='|' read -r rel chart ns img db extra <<<"$row"
    wanted "$rel" "$@" || continue
    if [[ "$mode" == upgrade && $# -eq 0 && "$SOAKED" == *" $rel "* ]]; then echo "-- skip $rel (soaked bridge: name it to upgrade it)"; continue; fi
    if [[ "$OPTIONAL" == *" $rel "* && $# -eq 0 ]]; then
      if [[ "$mode" == install ]]; then echo "-- skip $rel (optional: name it to install it)"; continue; fi
      if ((DRY)) || ! "${H[@]}" status "$rel" -n "$ns" >/dev/null 2>&1; then echo "-- skip $rel (optional, not installed)"; continue; fi
    fi
    tag="$(tag_of "$rel")"
    secret=(); [[ -n "$PULL_SECRET" ]] && secret=(--set "imagePullSecrets[0].name=$PULL_SECRET")
    echo "== $mode $rel  $img:$tag"
    local upload=() proto
    if [[ "$rel" == media-ingest ]]; then # the two upload-server images follow the same registry and manifest
      for proto in sftp smb; do
        upload+=(--set "uploadServers.$proto.image.repository=$(image_of "media-ingest-$proto")" --set "uploadServers.$proto.image.tag=$(tag_of "media-ingest-$proto")")
      done
    fi
    if [[ "$mode" == install ]]; then
      [[ "$db" == y ]] && run "deploy/$chart/db-init.sh"
      # shellcheck disable=SC2206
      args=($extra)
      [[ "$rel" == share-service && -f "$SITE_DIR/share-service.values.yaml" ]] && args+=(-f "$SITE_DIR/share-service.values.yaml")
      [[ "$rel" == source-controller ]] && args+=(--set "probeImage=$(image_of probe-worker):$(tag_of probe-worker)" --set "inputTestImage=$(image_of probe-worker):$(tag_of probe-worker)")
      [[ "$rel" == source-controller && -n "$(site_zone)" ]] && args+=(--set "contentCheck.timezone=$(site_zone)")
      if [[ "$PROFILE" == legacy-free && "$rel" == health-service ]]; then # clean-database owners without legacy-core (D12)
        args+=(--set-json "config.owners=[{\"name\":\"ts-analysis\",\"url\":\"http://ts-analysis-api.$ING.svc\",\"kind\":\"purge\",\"map\":{\"analyses\":\"analyses\"}},{\"name\":\"alarm-service\",\"url\":\"http://alarm-service-api.$STG.svc\",\"kind\":\"purge\",\"map\":{\"alarms\":\"alarms\"}},{\"name\":\"scte35-service\",\"url\":\"http://scte35-service-api.$STG.svc\",\"kind\":\"purge\",\"map\":{\"scte35\":\"scte35\"}},{\"name\":\"metrics-service\",\"url\":\"http://metrics-service-api.$STG.svc\",\"kind\":\"purge\",\"map\":{\"samples_1s\":\"metrics\",\"pid_1m\":\"pid_metrics\",\"srt_1m\":\"srt_metrics\"}}]")
      fi
      run "${H[@]}" upgrade --install "$rel" "deploy/$chart" -n "$ns" --set "image.repository=$(image_of "$img")" --set "image.tag=$tag" \
        ${secret[@]+"${secret[@]}"} ${args[@]+"${args[@]}"} ${upload[@]+"${upload[@]}"} --wait
      if [[ "$rel" == probe-gateway ]]; then # guide 5.11 step 3: media-catalog learns the in-use checkers
        run "${H[@]}" upgrade media-catalog deploy/media-catalog -n "$ING" --reset-then-reuse-values --set-json \
          "config.inUseUrls=[\"http://ts-analysis-api.$ING.svc.cluster.local\",\"http://probe-gateway.$STG.svc.cluster.local\"]"
      fi
    else
      args=()
      [[ "$rel" == source-controller ]] && args=(--set "inputTestImage=$(image_of probe-worker):$(tag_of probe-worker)")
      [[ "$rel" == source-controller && -n "$(site_zone)" ]] && args+=(--set "contentCheck.timezone=$(site_zone)")
      run "${H[@]}" upgrade "$rel" "deploy/$chart" -n "$ns" --reset-then-reuse-values --set "image.repository=$(image_of "$img")" \
        --set "image.tag=$tag" ${secret[@]+"${secret[@]}"} ${args[@]+"${args[@]}"} ${upload[@]+"${upload[@]}"} --wait
      if [[ "$rel" == probe-worker ]]; then
        echo "   note: probes already running change image through ProbeRollout.spec.image (guide 7.2), not through this release"
      fi
    fi
  done
}

check_site() { # install only: the shipped site files hold documentation addresses (192.0.2.x), which would produce broken network policies
  ((DRY)) && return 0
  [[ "${SITE_PLACEHOLDERS_OK:-0}" == 1 ]] && return 0
  if cat "$SITE_DIR"/*.yaml | sed 's/#.*//' | grep -q '192\.0\.2\.'; then
    echo "$SITE_DIR still has placeholder addresses (192.0.2.x). Copy it and edit the lines marked SITE:  cp -r deploy/site site" >&2; exit 2
  fi
}

case "$CMD" in
  plan) DRY=1; each install "$@";;
  install) check_site; each install "$@";;
  upgrade) each upgrade "$@";;
  pull-secret)
    ((IS_ECR)) || { echo "pull-secret is for ECR registries only (registry: $REG). Public images need no secret." >&2; exit 2; }
    for ns in "$STG" "$ING"; do
      if ((DRY)); then echo "+ (create/refresh Secret ecr-pull in $ns from 'aws ecr get-login-password --region $AWS_REGION')"; continue; fi
      "${K[@]}" -n "$ns" create secret docker-registry ecr-pull --docker-server="$ECR_REGISTRY" --docker-username=AWS \
        --docker-password="$(aws ecr get-login-password --region "$AWS_REGION")" --dry-run=client -o yaml | "${K[@]}" apply -f -
    done;;
  media-storage)
    f=deploy/media-catalog/storage/si-media.yaml
    if ((DRY)); then echo "+ apply $f with storageClassName=$RWX_CLASS size=$SI_MEDIA_SIZE volumeName=${SI_MEDIA_VOLUME:-<dynamic>}"; exit 0; fi
    sed -e "s|storageClassName: nfs.*|storageClassName: $RWX_CLASS|" -e "s|storage: 500Gi|storage: $SI_MEDIA_SIZE|" \
      ${SI_MEDIA_VOLUME:+-e "s|^  accessModes: \[ReadWriteMany\]|  accessModes: [ReadWriteMany]\n  volumeName: $SI_MEDIA_VOLUME|"} "$f" | "${K[@]}" apply -f -
    "${K[@]}" -n "$ING" wait --for=condition=complete job/si-media-init --timeout=180s;;
  status)
    printf '%-24s %-10s %-28s %s\n' RELEASE NAMESPACE DESIRED RUNNING
    for row in "${TABLE[@]}"; do
      IFS='|' read -r rel chart ns img _ _ <<<"$row"
      cur="$("${H[@]}" get values "$rel" -n "$ns" -a -o json 2>/dev/null | python3 -c 'import sys,json;print(json.load(sys.stdin)["image"]["tag"])' 2>/dev/null || echo "not installed")"
      desired="TAG_${rel//-/_}"; desired="${!desired:--}"   # an older manifest has no tag for a newer optional release
      printf '%-24s %-10s %-28s %s\n' "$rel" "${ns#streaminsight-}" "$desired" "$cur"
    done;;
  *) sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; exit 2;;
esac
