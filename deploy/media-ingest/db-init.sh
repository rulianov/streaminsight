#!/usr/bin/env bash
# Create the `ingest` database and role in the CloudNativePG cluster si-pg (namespace streaminsight-data) and hand the
# credentials to media-ingest as Secret `media-ingest-db` (key `uri`, name settable via APP_SECRET) in streaminsight-ingest. Idempotent. Run by the deployer
# BEFORE `helm upgrade --install media-ingest` (the pre-install migrate hook needs the Secret). Copied from deploy/notification-service/db-init.sh.
#
#   KUBECONFIG=<path> deploy/media-ingest/db-init.sh                  # never prints the kubeconfig or any password
#
# Uses the CNPG declarative API (operator 1.30): spec.managed.roles on the Cluster + a Database CR. The role password
# is random, kept only in two Secrets (ingest-db-credentials in streaminsight-data, media-ingest-db in streaminsight-ingest) and
# in a 0700 temp dir that is removed on exit. It is never passed on a command line or echoed.
# Env: DATA_NS (streaminsight-data) ING_NS (streaminsight-ingest) CLUSTER (si-pg) DB (ingest) ROLE (ingest) COMMENT (media-ingest; the CNPG role comment) APP_SECRET (media-ingest-db; must equal
#      database.secretName in the chart)
#      DRY_RUN=1  print what would change without touching the cluster (no kubectl calls)
set -euo pipefail
DATA_NS="${DATA_NS:-streaminsight-data}"; ING_NS="${ING_NS:-streaminsight-ingest}"
CLUSTER="${CLUSTER:-si-pg}"; DB="${DB:-ingest}"; ROLE="${ROLE:-ingest}"
CRED_SECRET="${ROLE}-db-credentials"; APP_SECRET="${APP_SECRET:-media-ingest-db}"; COMMENT="${COMMENT:-media-ingest}"
HOST="${CLUSTER}-rw.${DATA_NS}.svc"
if [[ "${DRY_RUN:-}" == "1" ]]; then
  cat <<TXT
would: ensure Secret ${CRED_SECRET} (basic-auth, user ${ROLE}, random password) in ${DATA_NS}
would: add managed role ${ROLE} (login, passwordSecret ${CRED_SECRET}) to Cluster ${CLUSTER}
would: apply Database CR ${DB} (owner ${ROLE}, cluster ${CLUSTER}) and wait for status.applied
would: ensure Secret ${APP_SECRET} key uri=postgresql://${ROLE}:<password>@${HOST}:5432/${DB}?sslmode=require in ${ING_NS}
TXT
  exit 0
fi
# KUBECONFIG optional: when unset kubectl uses its default (~/.kube/config). Never printed.
K() { if [[ -n "${KUBECONFIG:-}" ]]; then kubectl --kubeconfig="$KUBECONFIG" "$@"; else kubectl "$@"; fi; }
TMP="$(mktemp -d)"; chmod 700 "$TMP"; trap 'rm -rf "$TMP"' EXIT
umask 077

# 1. Credentials Secret (reuse the password if it already exists).
if K -n "$DATA_NS" get secret "$CRED_SECRET" >/dev/null 2>&1; then
  K -n "$DATA_NS" get secret "$CRED_SECRET" -o jsonpath='{.data.password}' | base64 -d > "$TMP/password"
  echo "secret $DATA_NS/$CRED_SECRET exists, password reused"
else
  openssl rand -hex 24 | tr -d '\n' > "$TMP/password"          # hex only: safe inside the connection URI
  printf '%s' "$ROLE" > "$TMP/username"
  K -n "$DATA_NS" create secret generic "$CRED_SECRET" --type=kubernetes.io/basic-auth \
    --from-file=username="$TMP/username" --from-file=password="$TMP/password" >/dev/null
  K -n "$DATA_NS" label secret "$CRED_SECRET" cnpg.io/reload=true app.kubernetes.io/part-of=streaminsight --overwrite >/dev/null
  echo "secret $DATA_NS/$CRED_SECRET created"
fi

# 2. Managed role on the Cluster (append; never replace roles of other services).
have_roles="$(K -n "$DATA_NS" get cluster "$CLUSTER" -o jsonpath='{.spec.managed.roles[*].name}')"
if [[ " $have_roles " == *" $ROLE "* ]]; then
  echo "role $ROLE already managed"
else
  role_json="{\"name\":\"$ROLE\",\"ensure\":\"present\",\"login\":true,\"passwordSecret\":{\"name\":\"$CRED_SECRET\"},\"comment\":\"$COMMENT\"}"
  if [[ -n "$have_roles" ]]; then
    K -n "$DATA_NS" patch cluster "$CLUSTER" --type=json -p "[{\"op\":\"add\",\"path\":\"/spec/managed/roles/-\",\"value\":$role_json}]" >/dev/null
  else
    K -n "$DATA_NS" patch cluster "$CLUSTER" --type=merge -p "{\"spec\":{\"managed\":{\"roles\":[$role_json]}}}" >/dev/null
  fi
  echo "role $ROLE added to cluster $CLUSTER"
fi

# 3. Database CR (the role must exist first: owner).
for _ in $(seq 60); do
  st="$(K -n "$DATA_NS" get cluster "$CLUSTER" -o jsonpath="{.status.managedRolesStatus.byStatus.reconciled}" 2>/dev/null || true)"
  [[ "$st" == *"\"$ROLE\""* || "$st" == *"$ROLE"* ]] && break; sleep 2
done
K apply -f - >/dev/null <<YAML
apiVersion: postgresql.cnpg.io/v1
kind: Database
metadata:
  name: $DB
  namespace: $DATA_NS
  labels: { app.kubernetes.io/part-of: streaminsight }
spec:
  name: $DB
  owner: $ROLE
  cluster: { name: $CLUSTER }
YAML
for _ in $(seq 60); do
  [[ "$(K -n "$DATA_NS" get database.postgresql.cnpg.io "$DB" -o jsonpath='{.status.applied}' 2>/dev/null)" == "true" ]] && break; sleep 2
done
[[ "$(K -n "$DATA_NS" get database.postgresql.cnpg.io "$DB" -o jsonpath='{.status.applied}')" == "true" ]] \
  || { echo "Database $DB not applied; see: kubectl -n $DATA_NS describe database.postgresql.cnpg.io $DB" >&2; exit 1; }
echo "database $DB applied"

# 4. Application Secret in the service namespace.
printf 'postgresql://%s:%s@%s:5432/%s?sslmode=require' "$ROLE" "$(cat "$TMP/password")" "$HOST" "$DB" > "$TMP/uri"
K -n "$ING_NS" create secret generic "$APP_SECRET" --from-file=uri="$TMP/uri" --dry-run=client -o yaml | K apply -f - >/dev/null
K -n "$ING_NS" label secret "$APP_SECRET" app.kubernetes.io/part-of=streaminsight --overwrite >/dev/null
echo "secret $ING_NS/$APP_SECRET ready (key uri)"
