#!/usr/bin/env bash
# Local (no cluster, no registry, no NATS server) checks for cycle 13: the source-controller and probe-worker unit suites, the stepped generator, the g15 evaluator, helm lint/template,
# `bash -n` of every gate script. Needs Python >= 3.11 with PyYAML, kopf, kubernetes, nats-py and helm, for example:
#   python3.12 -m venv .venv && .venv/bin/pip install -c services/source-controller/constraints.txt services/source-controller pyyaml nats-py
#   PYTHON=.venv/bin/python tests/cycle13/run-local.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PY="${PYTHON:-python3}"
echo ">> source-controller unit tests (sizing, hysteresis / cool-down, resize decisions, reconcile against a fake API)"
(cd "$ROOT/services/source-controller" && PYTHONPATH=src "$PY" -W ignore -m unittest discover -s tests -t .)
echo ">> probe-worker unit tests (130 baseline + 1.1.0 additions)"
(cd "$ROOT/services/probe-worker" && PYTHONPATH="src:$ROOT/src" "$PY" -W ignore -m unittest discover -s tests -t . 2>&1 | grep -v "^Task\|^task")
echo ">> cycle 13 helpers and charts"
(cd "$ROOT" && PYTHONPATH="services/source-controller/src" "$PY" -W ignore -m unittest tests.cycle13.test_gen tests.cycle13.test_charts tests.cycle13.test_g15)
echo ">> gate scripts: syntax"
for f in "$ROOT"/tests/cycle13/*.sh; do bash -n "$f"; done
echo "all cycle 13 local checks passed"
