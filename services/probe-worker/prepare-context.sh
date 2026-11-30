#!/usr/bin/env bash
# Assemble the probe-worker Kaniko build context. The streamscope package comes from the git baseline commit
# (never from the working tree; ./src is only read via `git archive`), the adapter from services/probe-worker.
# Usage: services/probe-worker/prepare-context.sh [--bench] [OUT_DIR]   (default: build-context/probe-worker, with --bench: build-context/probe-worker-bench)
# Then:  deploy/kaniko/build.sh probe-worker build-context/probe-worker "$(cat services/probe-worker/VERSION)-$(git rev-parse --short=7 HEAD)"
# --bench (cycle 14, test only): the context of the -bench image = Dockerfile.bench (as Dockerfile) + services/si-loadgen/{src,bin}; build it AFTER the production image
#   with --build-arg PROD_IMAGE=<ecr>/streaminsight/probe-worker:<tag> and tag <tag>-bench. The production context is unchanged.
set -euo pipefail
BENCH=0
if [ "${1:-}" = "--bench" ]; then BENCH=1; shift; fi
BASELINE="${BASELINE:-17b383e}"
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
SVC="$ROOT/services/probe-worker"
if [ "$BENCH" = 1 ]; then OUT="${1:-$ROOT/build-context/probe-worker-bench}"; else OUT="${1:-$ROOT/build-context/probe-worker}"; fi
if [ "$BENCH" = 1 ]; then
  rm -rf "$OUT"; mkdir -p "$OUT/si-loadgen"
  cp "$SVC/Dockerfile.bench" "$OUT/Dockerfile"
  cp -R "$ROOT/services/si-loadgen/src" "$ROOT/services/si-loadgen/bin" "$OUT/si-loadgen/"
  find "$OUT" -name __pycache__ -type d -prune -exec rm -rf {} +
  echo "bench context ready: $OUT (si-loadgen $(cat "$ROOT/services/si-loadgen/VERSION"); build with --build-arg PROD_IMAGE=<ecr>/streaminsight/probe-worker:$(cat "$SVC/VERSION")-<sha7>)"
  exit 0
fi
git -C "$ROOT" cat-file -e "${BASELINE}^{commit}" || { echo "baseline $BASELINE not found" >&2; exit 1; }
rm -rf "$OUT"; mkdir -p "$OUT/baseline"
git -C "$ROOT" archive "$BASELINE" pyproject.toml src tests | tar -x -C "$OUT/baseline"
cp "$SVC/Dockerfile" "$SVC/pyproject.toml" "$SVC/VERSION" "$SVC/constraints.txt" "$OUT/"
cp -R "$SVC/src" "$SVC/tests" "$SVC/api" "$OUT/"
find "$OUT" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "$BASELINE" > "$OUT/BASELINE_COMMIT"
echo "context ready: $OUT (baseline $(git -C "$ROOT" rev-parse --short "$BASELINE"), probe-worker $(cat "$SVC/VERSION"))"
