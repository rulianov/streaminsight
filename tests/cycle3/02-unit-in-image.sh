#!/usr/bin/env bash
# Unit tests inside the deployed image, in one-shot pods (NOT in a live API pod: cycle 2 finding). Three runs:
#  (1) baseline test_accessibility.py + test_features.py (audio tests), unchanged;
#  (2) media_batch service tests against a throwaway schema of the real `mediabatch` database, python as in a worker
#      pod (no init reaper);
#  (3) ProcessGroupKillTest alone with and without a reaper (shareProcessNamespace) plus a zombie probe, to decide whether
#      the grandchild "survival" is a test-harness artefact (zombie state Z under a non-reaping PID 1) or a real leak.
source "$(dirname "$0")/common.sh"
img=$(KI get deploy media-batch-api -o jsonpath='{.spec.template.spec.containers[0].image}')
POD=mb-unit-tests-$$
trap 'KI delete pod "$POD" --ignore-not-found --wait=false >/dev/null 2>&1; cleanup' EXIT
run_in_pod() { # $1 = shell command, $2 = lines of output to show, $3 = shareProcessNamespace (true|false)
  KI delete pod "$POD" --ignore-not-found --wait=true >/dev/null 2>&1
  local cmd; cmd=$(jq -Rn --arg c "$1" '$c')
  cat <<YAML | KI apply -f - >/dev/null || return 99
apiVersion: v1
kind: Pod
metadata: { name: $POD, labels: { app.kubernetes.io/name: mb-unit-tests } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  shareProcessNamespace: ${3:-false}
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: t
      image: $img
      command: ["sh", "-c", $cmd]
      env:
        - { name: MB_TEST_DB_URL, valueFrom: { secretKeyRef: { name: media-batch-db, key: uri } } }
        - { name: PYTHONWARNINGS, value: ignore }
        - { name: TMPDIR, value: /tmp }
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, appArmorProfile: { type: Unconfined } }
      resources: { requests: { cpu: 500m, memory: 1Gi }, limits: { memory: 4Gi } }
      volumeMounts: [ { name: tmp, mountPath: /tmp }, { name: legacy, mountPath: /var/lib/streamscope, readOnly: true } ]
  volumes: [ { name: tmp, emptyDir: {} }, { name: legacy, persistentVolumeClaim: { claimName: legacy-core-data, readOnly: true } } ]
YAML
  local i ph=""
  for ((i=0; i<900; i++)); do
    ph=$(KI get pod "$POD" -o jsonpath='{.status.phase}' 2>/dev/null)
    [[ "$ph" == "Succeeded" || "$ph" == "Failed" ]] && break; sleep 2
  done
  KI logs "$POD" 2>&1 | grep -v 'ResourceWarning\|tracemalloc' | tail -${2:-6}
  local rc; rc=$(KI get pod "$POD" -o jsonpath='{.status.containerStatuses[0].state.terminated.exitCode}' 2>/dev/null)
  KI delete pod "$POD" --ignore-not-found --wait=true >/dev/null 2>&1
  [[ "$ph" == "Succeeded" && "${rc:-1}" == "0" ]]
}
run_in_pod 'cd /opt/media-batch/baseline/tests && python -m unittest discover -s . -p "test_accessibility.py" 2>&1 | tail -4 && python -m unittest discover -s . -p "test_features.py" 2>&1' 8 \
  && ok "baseline test_accessibility.py + test_features.py pass unchanged" || bad "baseline tests failed"
out=$(run_in_pod 'cd /opt/media-batch && exec python -m unittest discover -s tests -t . 2>&1' 25); rc=$?
echo "$out" | tail -12
[[ $rc -eq 0 ]] && ok "media_batch unit tests pass (python exec'd as PID 1: no reaper)" || bad "media_batch unit tests failed without a reaper"
echo "$out" | grep -q 'skipped' && bad "some tests were skipped (PostgreSQL not used)" || ok "no skipped tests"
# (3) ProcessGroupKillTest, with and without a reaper.
T='cd /opt/media-batch && exec python -m unittest tests.test_misc.ProcessGroupKillTest 2>&1'
run_in_pod "$T" 4 false >/dev/null && ok "ProcessGroupKillTest passes without a reaper" || echo "NOTE: ProcessGroupKillTest fails without a reaper (see zombie probe below)"
run_in_pod "$T" 4 true && ok "ProcessGroupKillTest passes with a reaper (shareProcessNamespace: true)" || bad "ProcessGroupKillTest fails even with a reaper"
# Zombie probe: run_job(isolate=True) with a 1 s timeout on a shell that spawns `sleep 300`. Without a reaper the sleep must
# be dead-but-unreaped (state Z, parent = PID 1 or the harness), never running (R/S); run_job must return within 3 s; and
# the python process must be able to exit normally (zombies vanish with the pid namespace).
PROBE=$(cat <<'PY'
import os, subprocess, sys, tempfile, time
from pathlib import Path
from unittest import mock
from streamscope import worker as w
pidfile = Path(tempfile.mkdtemp()) / "pid"
real = subprocess.Popen
def popen(command, **kw):
    return real(["sh", "-c", f"sleep 300 & echo $! > {pidfile}; wait"], **kw)
t = time.time()
with mock.patch.object(w.subprocess, "Popen", popen):
    try:
        w.run_job("align", {}, None, timeout=1, isolate=True)
    except ValueError as e:
        print("run_job raised after %.1f s: %s" % (time.time() - t, e))
pid = int(pidfile.read_text()); time.sleep(0.5)
st = open("/proc/%d/stat" % pid).read().rsplit(")", 1)[1].split()
print("grandchild pid=%d state=%s ppid=%s  (python pid=%d, PID1 is %s)" % (pid, st[0], st[1], os.getpid(), open("/proc/1/comm").read().strip()))
sys.exit(0 if st[0] == "Z" else 3)
PY
)
out=$(run_in_pod "exec python -c '$(echo "$PROBE" | sed "s/'/'\"'\"'/g")'" 5 false); rc=$?
echo "$out"
if echo "$out" | grep -q 'state=Z'; then ok "orphaned grandchild is a zombie (dead, unreaped under a non-reaping PID 1): ProcessGroupKillTest failure is a test-harness artefact (os.kill(pid,0) succeeds on zombies)"
else bad "grandchild is not a zombie after run_job timeout: real leak ($out)"; fi
# (4) The worker's own kill path with python as PID 1 (as in a worker pod): a real align job (run_job isolate=True, ffmpeg
# decoders as grandchildren) is killed with media_batch.worker.kill_descendants (the function the SIGTERM handler and the heartbeat
# use). run_job must return (raise) promptly, no live descendant may remain, and the process must exit 0 even though the killed
# ffmpeg processes are zombies under PID 1. Zombies cost a process-table slot until the pod ends (one job per pod): harmless.
media_ensure
KILLPROBE=$(cat <<PY
import os, sys, threading, time, collections
from streamscope.worker import run_job
from media_batch.worker import kill_descendants
res = {}
def job():
    try:
        run_job("align", {"a": "$LGA", "b": "$LGB", "as": 0, "bs": 0, "search_s": 30, "cache_dir": "/tmp/cache"}, None, timeout=1800, isolate=True)
        res["r"] = "completed"
    except Exception as e:
        res["r"] = "raised: %s" % e
def table():
    c = collections.Counter()
    for p in os.listdir("/proc"):
        if p.isdigit() and int(p) not in (os.getpid(),):
            try:
                raw = open("/proc/%s/stat" % p).read(); c[raw[raw.rindex(")") + 2]] += 1
            except OSError:
                pass
    return dict(c)
t = threading.Thread(target=job); t.start(); time.sleep(8)
print("before kill: states", table(), "alive", t.is_alive())
t0 = time.time(); n = kill_descendants(); t.join(15)
print("killed %d descendants; run_job returned after %.2f s: %s" % (n, time.time() - t0, res.get("r")))
time.sleep(1.5); after = table(); print("after kill: states", after, "(pid 1 is %s)" % open("/proc/1/comm").read().strip())
live = sum(v for k, v in after.items() if k not in ("Z", "X"))
sys.exit(0 if (not t.is_alive() and live == 0) else 3)
PY
)
out=$(run_in_pod "exec python -c '$(echo "$KILLPROBE" | sed "s/'/'\"'\"'/g")'" 6 false); rc=$?
echo "$out"
[[ $rc -eq 0 ]] && ok "worker kill path with python as PID 1: run_job returned, no live descendant, process exited 0 (killed children: zombies only)" || bad "worker kill path failed (rc $rc)"
finish
