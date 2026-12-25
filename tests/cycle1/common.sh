# Sourced by the cycle 1 (web-ui) checks. Builds on tests/cycle0/common.sh (KUBECONFIG required, never printed).
# Optional env:
#   GATEWAY_URL (default http://192.0.2.105)   STG_NS (streaminsight-staging)   ING_NS (streaminsight-ingest)
#   BASELINE (7a24218)   RPS (10)   ROLLOUT_TIMEOUT (120s)
#   WEBUI_IMAGE_TAG   tag for helm-based rollouts (default: the tag currently deployed)
#   PROD_URL          optional http://192.0.2.159 : extra comparison against production (read-only GETs)
source "$(dirname "${BASH_SOURCE[0]}")/../cycle0/common.sh"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BASELINE="${BASELINE:-7a24218}"   # commit holding the served static UI (1.2.0: theme, icons, email destination form)
RPS="${RPS:-10}"
ROLLOUT_TIMEOUT="${ROLLOUT_TIMEOUT:-120s}"
UI_FILES=(index.html app.js styles.css notifications-guide.html)
UI_PATHS=(/ /index.html /app.js /styles.css /notifications-guide.html /theme-init.js /favicon.svg /favicon.ico /apple-touch-icon.png /icon-192.png /icon-512.png /site.webmanifest /reports.js /reports-guide.html /timeline.js)

sha() { if command -v sha256sum >/dev/null; then sha256sum | cut -d' ' -f1; else shasum -a 256 | cut -d' ' -f1; fi; }
# Hash of a file at the git baseline (never the working tree).
baseline_sha() { git -C "$ROOT" show "$BASELINE:src/streamscope/static/$1" | sha; }
# Hash of the body returned by URL (no Accept-Encoding, so no gzip).
url_sha() { curl -s --max-time 20 "$1" | sha; }
code_of() { curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$@"; }

# Start/stop a port-forward to legacy-core (hostNetwork pod; direct, bypasses the Gateway). Sets LEGACY_URL.
LEGACY_PF_PID=""
legacy_pf_start() {
  local port="${LEGACY_PF_PORT:-18081}"
  K -n "$ING_NS" port-forward svc/legacy-core "$port:80" >/dev/null 2>&1 &
  LEGACY_PF_PID=$!
  LEGACY_URL="http://127.0.0.1:$port"
  for _ in $(seq 30); do curl -s -o /dev/null --max-time 2 "$LEGACY_URL/api/health" && return 0; sleep 1; done
  return 1
}
legacy_pf_stop() { [[ -n "$LEGACY_PF_PID" ]] && kill "$LEGACY_PF_PID" 2>/dev/null; LEGACY_PF_PID=""; }

# Paced load: RPS requests per second (alternating / and /app.js) in the background until load_stop.
# Status codes (000 = connection failure/timeout) go to $LOAD_LOG, one per line.
LOAD_LOG=""; LOAD_PID=""
load_start() {
  LOAD_LOG="$(mktemp)"
  (
    i=0; gap=$(awk -v r="$RPS" 'BEGIN{printf "%.3f", 1/r}')
    while :; do
      p="/"; (( i % 2 )) && p="/app.js"; i=$((i+1))
      ( curl -s -o /dev/null -w '%{http_code}\n' --max-time 10 "$GATEWAY_URL$p" >> "$LOAD_LOG" ) &
      sleep "$gap"
    done
  ) &
  LOAD_PID=$!
}
load_stop() {
  [[ -n "$LOAD_PID" ]] && { kill "$LOAD_PID" 2>/dev/null; wait "$LOAD_PID" 2>/dev/null; }
  LOAD_PID=""; sleep 11   # let in-flight requests finish (max-time 10)
}
# Prints "total non2xx" for the load log.
load_summary() { awk '{t++} $1 !~ /^[23]/ {b++} END{printf "%d %d\n", t, b}' "$LOAD_LOG"; }

HELM_RELEASE="${HELM_RELEASE:-web-ui}"
HELM() { helm --kubeconfig "$KUBECONFIG" -n "$STG_NS" "$@"; }
deployed_tag() { K -n "$STG_NS" get deploy web-ui -o jsonpath='{.spec.template.spec.containers[0].image}' | sed 's/.*://'; }
deployed_repo() { K -n "$STG_NS" get deploy web-ui -o jsonpath='{.spec.template.spec.containers[0].image}' | sed 's/:[^:]*$//'; }
trap 'legacy_pf_stop; [[ -n "$LOAD_PID" ]] && kill "$LOAD_PID" 2>/dev/null; [[ -n "$LOAD_LOG" ]] && rm -f "$LOAD_LOG"' EXIT
