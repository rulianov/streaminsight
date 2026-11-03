#!/usr/bin/env bash
# 7.0 Preconditions: identical tools / pinned libraries / streamscope modules in the legacy-core and ts-analysis images, python 3.12,
# EVENTS stream and the CNPG role, id base 1,000,000, retention, media_dirs and the read-only media mount, uid 10001 can read all media.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
img=$(img_of); tag=${img##*:}; echo "image: ${img##*/}"
sums() { KI exec deploy/$1 "${@:2}" -- sh -c 'for t in ffmpeg ffprobe; do p=$(command -v $t) || { echo "$t MISSING"; continue; }; echo "$t $(sha256sum "$p" | cut -c1-64)"; done' 2>/dev/null; }
a=$(sums legacy-core -c legacy-core); b=$(sums ts-analysis-api)
[[ -n "$a" && "$a" == "$b" && "$a" != *MISSING* ]] && ok "ffmpeg and ffprobe binaries are byte-identical in both images" || { bad "tool binaries differ"; diff <(echo "$a") <(echo "$b"); }
pins() { KI exec deploy/$1 "${@:2}" -- pip freeze 2>/dev/null | grep -v '^WARNING' | grep -viE '^(ts-analysis|nats-py|streamscope|-e )' | sort; }
a=$(pins legacy-core -c legacy-core); b=$(pins ts-analysis-api)
miss=$(comm -23 <(echo "$a") <(echo "$b")); extra=$(comm -13 <(echo "$a") <(echo "$b") | tr '\n' ' ')
[[ -n "$a" && -z "$miss" ]] && ok "every legacy-core pin is identical in the service image ($(echo "$a" | wc -l | tr -d ' ') packages; the service adds: $extra)" || { bad "library pins differ"; echo "legacy pins missing or different in the service: $miss"; }
pv() { KI exec deploy/$1 "${@:2}" -- python --version 2>&1; }
[[ "$(pv ts-analysis-api)" == "Python 3.12"* && "$(pv ts-analysis-api)" == "$(pv legacy-core -c legacy-core)" ]] && ok "python $(pv ts-analysis-api | cut -d' ' -f2) in both images (3.12)" || bad "python versions: $(pv ts-analysis-api) / $(pv legacy-core -c legacy-core)"
nv=$(KI exec deploy/ts-analysis-api -- python -c "import importlib.metadata as m; print(m.version('nats-py'))" 2>/dev/null); [[ "$nv" == 2.16.0 ]] && ok "nats-py $nv installed" || bad "nats-py '$nv'"
pyh() { KI exec deploy/$1 "${@:2}" -- sh -c 'cd "$(python -c "import streamscope,os;print(os.path.dirname(streamscope.__file__))")" && sha256sum *.py static/app.js | sha256sum | cut -c1-16; sha256sum analyzer.py psi_export.py worker.py monitor.py app.py store.py | cut -c1-12 | tr "\n" " "'; }
ha=$(pyh legacy-core -c legacy-core 2>/dev/null); hb=$(pyh ts-analysis-api 2>/dev/null)
[[ -n "$ha" && "$ha" == "$hb" ]] && ok "streamscope package identical in both images (all modules + static: ${ha%%$'\n'*}; analyzer/psi_export/worker/monitor/app/store hashes: ${ha##*$'\n'})" || { bad "streamscope differs between the images"; diff <(echo "$ha") <(echo "$hb"); }
# helm release / pods
st=$(HELM status "$HELM_RELEASE" -o json | jq -r '.info.status'); rev=$(HELM status "$HELM_RELEASE" -o json | jq -r '.version')
[[ "$st" == deployed ]] && ok "helm release $HELM_RELEASE revision $rev deployed" || bad "release status $st"
n=$(api_pods | wc -l | tr -d ' '); r=$(KI get pods -l app.kubernetes.io/name=ts-analysis,app.kubernetes.io/component=api -o jsonpath='{range .items[*]}{.status.containerStatuses[0].restartCount}{" "}{end}')
(( n >= 2 )) && [[ "${r// /}" =~ ^0+$ ]] && ok "$n API pods ready, restarts: $r" || bad "API pods $n restarts '$r'"
[[ "$tag" =~ ^[0-9]+\.[0-9]+\.[0-9]+-[0-9a-f]{7}$ ]] && ok "image tag format <semver>-<sha7> ($tag)" || bad "image tag $tag"
sha=${tag##*-}; git -C "$ROOT" cat-file -e "$sha^{commit}" 2>/dev/null && ok "tag sha $sha is a commit of this repository" || bad "tag sha $sha unknown"
KI get hpa ts-analysis-api -o jsonpath='{.spec.minReplicas}-{.spec.maxReplicas}' | grep -qx '2-4' && ok "HPA 2..4" || bad "HPA"
[[ "$(KI get scaledjob ts-analysis-worker -o jsonpath='{.spec.maxReplicaCount} {.spec.scalingStrategy.strategy} {.spec.jobTargetRef.template.spec.containers[0].resources.requests.cpu} {.spec.jobTargetRef.template.spec.containers[0].resources.limits.memory}')" == "4 accurate 1 4Gi" ]] && ok "ScaledJob max 4, accurate, 1 CPU request, 4Gi limit" || bad "ScaledJob spec: $(KI get scaledjob ts-analysis-worker -o jsonpath='{.spec.maxReplicaCount} {.spec.scalingStrategy.strategy}')"
# routes
r=$(K -n "$ING_NS" get httproute ts-analysis -o jsonpath='{range .spec.rules[*].matches[*]}{.path.type}={.path.value} {end}'); d=$(K -n "$ING_NS" get httproute ts-analysis-db -o jsonpath='{range .spec.rules[*].matches[*]}{.path.type}={.path.value} {end}')
[[ "$r" == "Exact=/api/analyze Exact=/api/analyses PathPrefix=/api/analysis " && "$d" == "Exact=/api/database " ]] && ok "routes: $r| $d" || bad "routes differ: '$r' '$d'"
# EVENTS stream and role state
si=$(nats_tool info); echo "  EVENTS: $si"
[[ "$(echo "$si" | jq -c '.subjects|sort')" == '["si.v1.analysis.>","si.v1.scte35.>"]' ]] && ok "EVENTS stream has subjects si.v1.scte35.> and si.v1.analysis.>" || bad "EVENTS subjects"
echo "$si" | jq -e '.retention|test("limits|LIMITS")' >/dev/null && echo "$si" | jq -e '.max_age_s==604800 and .max_bytes==268435456 and .duplicate_window_s==120 and .replicas==1' >/dev/null && ok "EVENTS: limits retention, 7 d, 256 MiB, 2 min duplicate window, 1 replica" || bad "EVENTS config"
k=$(K -n "$DATA_NS" get cluster si-pg -o jsonpath='{range .spec.managed.roles[*]}{.name}{"\n"}{end}' | grep -x analysis); [[ -n "$k" ]] && ok "CNPG managed role 'analysis' is in the cluster spec" || bad "role analysis not managed"
[[ "$(K -n "$DATA_NS" get database.postgresql.cnpg.io analysis -o jsonpath='{.status.applied}')" == true ]] && ok "Database CR analysis applied" || bad "Database CR analysis not applied"
[[ "$(db_sql "SELECT current_database() || ' ' || current_user || ' ' || (SELECT rolcanlogin FROM pg_roles WHERE rolname=current_user) || ' super=' || (SELECT rolsuper FROM pg_roles WHERE rolname=current_user)")" == "analysis analysis true super=false" ]] && ok "service connects as role analysis (login, not superuser) to database analysis" || bad "db identity: $(db_sql "SELECT current_database(), current_user")"
KI get secret ts-analysis-db >/dev/null 2>&1 && ok "Secret ts-analysis-db exists" || bad "Secret ts-analysis-db missing"
# id base
env_base=$(KI get deploy ts-analysis-api -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="TA_ID_BASE")].value}')
seqstart=$(db_sql "SELECT seqstart FROM pg_sequence WHERE seqrelid = pg_get_serial_sequence('analyses','id')::regclass")
minid=$(db_sql "SELECT coalesce(min(id), 0) FROM analyses")
[[ "$env_base" == 1000000 ]] && ok "TA_ID_BASE=1000000 (rendered as an integer, not 1e+06)" || bad "TA_ID_BASE='$env_base'"
[[ "$seqstart" == 1000000 ]] && ok "analyses.id identity starts at 1000000" || bad "identity start $seqstart"
[[ "$minid" == 0 || "$minid" -ge 1000000 ]] && ok "no service row below the base (min id $minid)" || bad "row below the base: $minid"
nxt=$(db_sql "SELECT coalesce((SELECT last_value FROM pg_sequences WHERE sequencename='analyses_id_seq'), 0)"); [[ "$nxt" == 0 || "$nxt" -ge 1000000 ]] && ok "sequence last_value $nxt >= base" || bad "sequence last_value $nxt below the base"
mx=$(curl -s "$L/api/analyses?limit=5000" | jq '[.[].id]|max'); (( mx < 1000000 )) && ok "legacy ids stay far below the base (max $mx)" || bad "legacy max id $mx"
# retention / media_dirs / roots
ret=$(curl -s "$L/api/status" | jq -r .retention_days); tr_=$(KI get deploy ts-analysis-api -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="TA_RETENTION_DAYS")].value}')
[[ "$ret" == "$tr_" && "$ret" == 30 ]] && ok "TA_RETENTION_DAYS=$tr_ equals /api/status retention_days" || bad "retention: status $ret, env $tr_"
md=$(KI exec deploy/legacy-core -c legacy-core -- python -c "import json;print(json.dumps(json.load(open('/var/lib/streamscope/config/config.json')).get('media_dirs')))" 2>/dev/null)
roots=$(KI get deploy ts-analysis-api -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="TA_MEDIA_ROOTS")].value}')
[[ "$md" == "[]" ]] && ok "staging media_dirs = [] (TA_MEDIA_ROOTS=$roots)" || bad "staging media_dirs=$md not covered by $roots"
cd_=$(KI exec deploy/legacy-core -c legacy-core -- python -c "import json;c=json.load(open('/var/lib/streamscope/config/config.json'));print(c['capture_dir'],c['upload_dir'])" 2>/dev/null)
[[ "$cd_" == "/var/lib/streamscope/captures /var/lib/streamscope/uploads" ]] && ok "legacy capture_dir/upload_dir = the service roots" || bad "legacy roots: $cd_"
# media mount is read-only, in the API and in a worker spec
wt=$(KI exec deploy/ts-analysis-api -- sh -c "touch $UP/si6-write-test 2>&1" 2>&1); echo "$wt" | grep -qi 'read-only\|denied' && ok "media mount is read-only in the API pod (touch refused)" || { bad "API pod can write to uploads/"; KI exec deploy/legacy-core -c legacy-core -- rm -f $UP/si6-write-test; }
[[ "$(KI get scaledjob ts-analysis-worker -o jsonpath='{.spec.jobTargetRef.template.spec.volumes[?(@.name=="media")].persistentVolumeClaim.readOnly}')" == true ]] && ok "worker volume claim is readOnly" || bad "worker volume not readOnly"
# uid 10001 reads everything: a pod with the worker's security context and the media volume
POD=ta6-readcheck-$$
trap 'KI delete pod "$POD" --ignore-not-found --wait=false >/dev/null 2>&1; cleanup' EXIT
KI delete pod "$POD" --ignore-not-found --wait=true >/dev/null 2>&1
SCRIPT='id -u; n=0; bad=0
for f in $(find /var/lib/streamscope/captures /var/lib/streamscope/uploads -type f); do n=$((n+1)); head -c1 "$f" >/dev/null 2>&1 || { bad=$((bad+1)); echo UNREADABLE $f; }; done
find /var/lib/streamscope/captures /var/lib/streamscope/uploads -type d \( ! -readable -o ! -executable \) | sed "s/^/NOACCESS /"
echo files=$n unreadable=$bad'
cmd=$(jq -Rn --arg c "$SCRIPT" '$c')
cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: $POD }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: t
      image: $img
      command: ["sh", "-c", $cmd]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true }
      volumeMounts: [ { name: legacy, mountPath: /var/lib/streamscope, readOnly: true } ]
  volumes: [ { name: legacy, persistentVolumeClaim: { claimName: legacy-core-data, readOnly: true } } ]
YAML
for ((i=0; i<90; i++)); do ph=$(KI get pod "$POD" -o jsonpath='{.status.phase}' 2>/dev/null); [[ "$ph" == Succeeded || "$ph" == Failed ]] && break; sleep 1; done
out=$(KI logs "$POD" 2>&1); echo "$out" | tail -4
echo "$out" | grep -q '^10001$' && echo "$out" | grep -q 'unreadable=0' && ! echo "$out" | grep -q 'UNREADABLE\|NOACCESS' && ok "uid 10001 reads every file under captures/ and uploads/ ($(echo "$out" | grep -o 'files=[0-9]*'))" || bad "uid 10001 cannot read some media"
finish
