#!/usr/bin/env bash
# p99 fsync/commit latency on the default (NFS) class for PostgreSQL (pgbench single-row commits in the
# CNPG pod) and for a NATS-like file store (4 KiB write + fsync on a scratch PVC of the same class).
# FSYNC_SC=<class> selects the StorageClass of the scratch PVC (default: cluster default). Reports numbers; FAIL if p99 > P99_LIMIT_MS (plan 6.1: then PG and NATS move to local-path).
source "$(dirname "$0")/common.sh"
POD=si-pg-1
# --- PostgreSQL: autocommit inserts, per-transaction latencies from pgbench -l ---
K -n "$DATA_NS" exec "$POD" -c postgres -- sh -c '
cd /controller/tmp && rm -f pgb_* &&
psql -h /controller/run -U postgres -d si -qc "DROP TABLE IF EXISTS si_fsync_probe; CREATE TABLE si_fsync_probe(id bigserial primary key, t timestamptz default now(), pad text);" &&
echo "INSERT INTO si_fsync_probe(pad) VALUES (repeat(chr(97),200));" > pgb_ins.sql &&
pgbench -h /controller/run -U postgres -d si -n -f pgb_ins.sql -c 1 -T 30 -l --log-prefix=pgb_ >/dev/null 2>&1 &&
cat pgb_* | awk "{print \$3}" | sort -n | awk "{a[NR]=\$1} END{printf \"%d %.3f %.3f\n\", NR, a[int(NR*0.5)]/1000, a[int(NR*0.99)]/1000}" &&
psql -h /controller/run -U postgres -d si -qc "DROP TABLE si_fsync_probe;"; rm -f pgb_*' > /tmp/si-pg-fsync.$$ 2>&1
read -r n p50 p99 < <(tail -1 /tmp/si-pg-fsync.$$); rm -f /tmp/si-pg-fsync.$$
echo "PostgreSQL commits=$n p50=${p50}ms p99=${p99}ms"
python3 -c "import sys; sys.exit(0 if float('${p99:-9999}')<=$P99_LIMIT_MS else 1)" && ok "PG p99 commit ${p99} ms <= ${P99_LIMIT_MS} ms" || bad "PG p99 commit ${p99:-n/a} ms > ${P99_LIMIT_MS} ms (use local-path)"

# --- NATS-like: 4 KiB append + fsync on a scratch PVC (default StorageClass) ---
K -n "$STG_NS" apply -f - >/dev/null <<YAML
apiVersion: v1
kind: PersistentVolumeClaim
metadata: { name: si-fsync-probe }
spec: { accessModes: [ReadWriteOnce], ${FSYNC_SC:+storageClassName: $FSYNC_SC,} resources: { requests: { storage: 1Gi } } }
YAML
OVR='{"spec":{"containers":[{"name":"si-fsync","image":"python:3.12-slim","command":["python3","-c","import os,time\nfd=os.open(\"/data/probe\",os.O_WRONLY|os.O_CREAT|os.O_APPEND)\nb=b\"x\"*4096\nl=[]\nfor _ in range(3000):\n  t=time.perf_counter();os.write(fd,b);os.fsync(fd);l.append((time.perf_counter()-t)*1000)\nl.sort()\nprint(\"%.3f %.3f\"%(l[len(l)//2],l[int(len(l)*0.99)]))\nos.unlink(\"/data/probe\")"],"volumeMounts":[{"name":"d","mountPath":"/data"}]}],"volumes":[{"name":"d","persistentVolumeClaim":{"claimName":"si-fsync-probe"}}]}}'
res=$(K -n "$STG_NS" run si-fsync --image=python:3.12-slim --restart=Never --rm -i --quiet --overrides="$OVR" 2>/dev/null | tail -1)
K -n "$STG_NS" delete pvc si-fsync-probe --ignore-not-found >/dev/null 2>&1
read -r np50 np99 <<<"$res"
echo "NATS-like (class=${FSYNC_SC:-default}) fsync p50=${np50}ms p99=${np99}ms"
python3 -c "import sys; sys.exit(0 if float('${np99:-9999}')<=$P99_LIMIT_MS else 1)" && ok "NATS-like p99 fsync ${np99} ms <= ${P99_LIMIT_MS} ms" || bad "NATS-like p99 fsync ${np99:-n/a} ms > ${P99_LIMIT_MS} ms (use local-path)"
finish
