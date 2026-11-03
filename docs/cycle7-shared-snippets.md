# Cycle 7: snippets for the shared files (applied by the main session when merging)

Parallel agents must not edit these files. Nothing below has been applied. Design: `docs/cycle7-bridge-alarms.md`; implementation notes: `docs/cycle7-implementation-notes.md`.

## 1. `deploy/platform/cnpg/cluster.yaml`: managed role `alarms`

Append to `spec.managed.roles` (the password Secret `alarms-db-credentials` is created by `deploy/alarm-service/db-init.sh`, as for the other roles):

```yaml
      - name: alarms             # cycle 7; password Secret created by deploy/alarm-service/db-init.sh
        ensure: present
        login: true
        passwordSecret:
          name: alarms-db-credentials
```

## 2. `deploy/platform/nats/streams.yaml`: EVENTS subject `si.v1.alarm.>`, `max_bytes` 768 MiB, KV bucket `SI_LEGACY_BRIDGE`

(a) Fresh clusters: change the EVENTS JSON in the bootstrap Job to

```json
{"name":"EVENTS","subjects":["si.v1.scte35.>","si.v1.analysis.>","si.v1.alarm.>"],"retention":"limits","storage":"file","discard":"old","max_age":604800000000000,"max_bytes":805306368,"max_msgs":-1,"max_msg_size":-1,"max_msgs_per_subject":-1,"max_consumers":-1,"num_replicas":1,"duplicate_window":120000000000}
```

(b) Existing clusters (the stream exists, so `stream add` is skipped): add an idempotent edit after the `EVENTS exists` branch. Never add `si.v1.legacy.>`: the resync subject
`si.v1.legacy.bridge.resync.alarms` is core request-reply and a stream on it would answer with a PubAck (cycle 6 rule).

```sh
              # Cycle 7: alarms. Idempotent: only edits when the subject is missing.
              if ! nats $S stream info EVENTS -j | grep -q 'si.v1.alarm.'; then
                nats $S stream edit EVENTS --subjects "si.v1.scte35.>,si.v1.analysis.>,si.v1.alarm.>" --max-bytes 768MiB --force
              fi
              # Cycle 7: legacy-bridge state (one key, CAS-updated). history 1, file storage, 1 replica, 16 MiB.
              if nats $S kv info SI_LEGACY_BRIDGE >/dev/null 2>&1; then echo "SI_LEGACY_BRIDGE exists"; else
                nats $S kv add SI_LEGACY_BRIDGE --history 1 --storage file --replicas 1 --max-bucket-size 16MiB
              fi
              nats $S stream info EVENTS -j | grep -q 'si.v1.alarm.'
              nats $S stream info KV_SI_LEGACY_BRIDGE >/dev/null
```

- Update the file's header comment: `EVENTS 7 d / 768 MiB (cycle 6, raised in cycle 7)`.
- JetStream total: `TELEMETRY` 2 GiB + `EVENTS` 768 MiB + KV 16 MiB is about 2.77 GiB, below `maxSize: 3Gi` in `deploy/platform/nats/values.yaml`. The server may reject limits above the store size
  (unverified): the deployer checks that `stream edit` succeeds.
- The tester asserts `max_bytes` 805306368 and the three subjects (design 8.1).

## 3. `deploy/README.md`: new section `### 5.7 Cycle 7: legacy-bridge and alarm-service`

Place after 5.6 (sections 5.5 cycle 6 and 5.6 cycle 5 already exist, out of cycle order, so 5.7 is the next number). Text:

````markdown
### 5.7 Cycle 7: legacy-bridge and alarm-service

Two independently deployable services. **legacy-bridge** (`streaminsight-ingest`, Deployment, `Recreate`, no database, no route) tails legacy-core's SQLite read-only (separate pod on the
legacy-core node, PVC `legacy-core-data` mounted `readOnly`, `file:...?mode=ro`, a fresh connection per pass, never `immutable=1`) and publishes `si.v1.alarm.raised` to `EVENTS`.
**alarm-service** (`streaminsight-staging`: `alarm-service-api` 2..6 pods with HPA and PDB, `alarm-service-ingest` 1 pod) owns PostgreSQL database `alarms` and serves `GET /api/alarms/list|summary|timeline|facets`,
`GET /api/alarms` (byte-identical JSON to the monolith) plus the additive `/v1/alarms` API (ack, report). Window: **no backfill**; the bridge's `window_start_ts` (first start) is the oldest alarm the service
holds. Design: `docs/cycle7-bridge-alarms.md`; implementation notes: `docs/cycle7-implementation-notes.md`.

```bash
aws ecr create-repository --repository-name streaminsight/alarm-service --image-tag-mutability IMMUTABLE --region us-east-1
aws ecr create-repository --repository-name streaminsight/legacy-bridge --image-tag-mutability IMMUTABLE --region us-east-1
# 1. platform (main session): role `alarms` in deploy/platform/cnpg/cluster.yaml; EVENTS subject si.v1.alarm.> + max_bytes 768MiB and KV bucket SI_LEGACY_BRIDGE in deploy/platform/nats/streams.yaml.
deploy/platform/install.sh                                # or only the nats-streams-bootstrap Job
kubectl -n streaminsight-data run nats-check --rm -i --restart=Never --image=natsio/nats-box:0.20.0 -- nats --server nats://nats:4222 stream info EVENTS -j   # si.v1.alarm.>, max_bytes 805306368
# 2. database: role + Database CR in si-pg, Secret alarm-service-db in streaminsight-staging (no password is printed)
DB=alarms ROLE=alarms APP_SECRET=alarm-service-db COMMENT=alarm-service ING_NS=streaminsight-staging deploy/alarm-service/db-init.sh
# 3. spike T0 (docs/cycle7-implementation-notes.md section 5): read-only WAL access on the live legacy database. STOP if it fails.
# 4. images
services/alarm-service/prepare-context.sh                 # baseline 1eab3b9 streamscope + alarm_service -> build-context/alarm-service
deploy/kaniko/build.sh alarm-service build-context/alarm-service 1.0.0-<sha7>
services/legacy-bridge/prepare-context.sh                 # no baseline needed -> build-context/legacy-bridge
deploy/kaniko/build.sh legacy-bridge build-context/legacy-bridge 1.0.0-<sha7>
# 5. alarm-service first (route OFF), then the bridge (this sets window_start_ts)
helm upgrade --install alarm-service deploy/alarm-service -n streaminsight-staging --set route.enabled=false \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/alarm-service --set image.tag=1.0.0-<sha7> --wait
helm upgrade --install legacy-bridge deploy/legacy-bridge -n streaminsight-ingest \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/legacy-bridge --set image.tag=1.0.0-<sha7> --wait
# 6. gate A, then the 24 h soak; only after the soak passes switch traffic:
helm upgrade alarm-service deploy/alarm-service -n streaminsight-staging --reset-then-reuse-values --set route.enabled=true
```

- A pre-install/pre-upgrade hook Job runs `python -m alarm_service migrate` (idempotent, expand-only). `db-init.sh` must run first. Keep `APP_SECRET` equal to `database.secretName`
  (default `alarm-service-db`). `ING_NS` must be `streaminsight-staging` (the script default).
- **`route.enabled` defaults to false.** Enable it only after the 24 h soak: without a backfill the Alarms tab would show an empty history for older ranges. Rollback of traffic:
  `--reset-then-reuse-values --set route.enabled=false` (legacy-core never stopped storing alarms; the bridge and ingest keep the service current for the next enable). Route:
  Exact `/api/alarms`, PathPrefix `/api/alarms`, PathPrefix `/v1/alarms`.
- **`config.idBase` (1000000000) must never be lowered after go-live** (native/probe alarm ids; legacy rowids stay far below).
- **Ack and report**: the monolith has neither an alarm ack nor an alarm spreadsheet (only the UI's client-side CSV). `/v1/alarms/ack|unack` and `/v1/alarms/report` are additive, service-only and
  not used by the UI. `acknowledged` in `/api/alarms*` is the service's value (0 until `/v1` is used).
- **Deletes in legacy** (`DELETE /api/database` scopes `all`/`stream`, shutdown prune) are mirrored by anti-entropy within about 2 x `config.antiEntropySeconds` (60 s). `POST /v1/admin/resync` runs a round immediately. The gauge `alarms_antientropy_mismatched_blocks` (ingest `/metrics`) counts repaired sync messages and is 0 in steady state.
- **DB down**: while `config.legacyFallback` is true the API forwards `GET /api/alarms*` to legacy-core (`X-SI-Upstream: legacy-core`); otherwise 503 `database unavailable`.
- **Bridge safety**: it never writes to the SQLite file (read-only mount and `mode=ro`), holds no lock between passes and exits 1 on a KV revision conflict (second bridge).
  `config.testExitAfterPublish` is a tester-only fault injection; keep it empty. `legacy.readOnly=false` (read-write mount) is the weaker fallback of design 2.1 and needs the user's approval.
- NATS and legacy-core are not readiness conditions of any pod.
````

(Also in README section 5 "Deployment order": nothing to change; item 7 already says "legacy-bridge and alarm-service".)

## 4. `docs/migration-plan.md`: corrections found by the design (F2) and the cycle 7 status

- Cycle 7 and Appendix A: remove the "ack write-through" and "xls/xlsx alarm report" items from the monolith parity list. The monolith has **no alarm ack** (the `alarms.acknowledged` column is never written, no endpoint, no UI control) and **no xls/xlsx alarm report**
  (`app.py:501` `_alarm_report` is the JSON list/summary/timeline; `spreadsheets.py` handles inputs only; the UI CSV is built in the browser). Both are additive `/v1` features of alarm-service (P2).
- Cycle 7 decisions to record: bridge as a separate read-only pod; tail by rowid + ts guard; end-to-end anti-entropy (`si.v1.alarm.sync`); database `alarms`/role `alarms`; EVENTS `si.v1.alarm.>` and 768 MiB; KV `SI_LEGACY_BRIDGE`;
  route disabled until the 24 h soak passes.
- F1 (staging multicast inputs stopped receiving, alarms at about 52k/day) and F3 (cycle 9 must tail `metrics`, `pid_metrics`, `srt_metrics` by `ts`, not rowid) from the design stay as written.
- Coder findings to add under cycle 7: see `docs/cycle7-implementation-notes.md` section 6 (legacy `buckets=0` crashes the monolith with an unhandled ZeroDivisionError and drops the connection; the service inherits the same code path).
