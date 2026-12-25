#!/usr/bin/env bash
# Assemble the probe-worker build context: the shared code (pyproject.toml, src, tests) into baseline/, and services/probe-worker.
# Usage: services/probe-worker/prepare-context.sh [--bench] [OUT_DIR]   (default: build-context/probe-worker, with --bench: build-context/probe-worker-bench)
# Then:  deploy/kaniko/build.sh probe-worker build-context/probe-worker <tag>      (or: ./si build probe-worker)
# --bench (test only): the context of the -bench image = Dockerfile.bench (as Dockerfile) + services/si-loadgen/{src,bin}; build it AFTER the production image
#   with --build-arg PROD_IMAGE=<registry>/probe-worker:<tag> and tag <tag>-bench. The production context is unchanged.
set -euo pipefail
BENCH=0
if [ "${1:-}" = "--bench" ]; then BENCH=1; shift; fi
source "$(dirname "$0")/../context-lib.sh"
if [ "$BENCH" = 1 ]; then OUT="${1:-$ROOT/build-context/probe-worker-bench}"; else OUT="${1:-$ROOT/build-context/probe-worker}"; fi
rm -rf "$OUT"; mkdir -p "$OUT"
if [ "$BENCH" = 1 ]; then
  mkdir -p "$OUT/si-loadgen"
  cp "$ROOT/services/probe-worker/Dockerfile.bench" "$OUT/Dockerfile"
  si_copy "$OUT/.tree" services/si-loadgen/src services/si-loadgen/bin
  cp -R "$OUT/.tree/services/si-loadgen/." "$OUT/si-loadgen/"; rm -rf "$OUT/.tree"
  si_stamp "$OUT"
  echo "bench context ready: $OUT (build with --build-arg PROD_IMAGE=<registry>/probe-worker:<tag>)"
  exit 0
fi
si_shared "$OUT" tests
si_service "$OUT" probe-worker Dockerfile pyproject.toml constraints.txt src tests api
si_stamp "$OUT"
echo "context ready: $OUT (probe-worker $VERSION, commit $COMMIT)"
