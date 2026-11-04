#!/usr/bin/env bash
# Local (no cluster, no registry, no NATS server) checks for cycle 11: the unit suites of both services, the chart renderings and the
# baseline's own input tests. Needs a Python >= 3.11 with the baseline dependencies and the two service dependencies, for example:
#   python3.12 -m venv .venv && .venv/bin/pip install -c services/source-registry/constraints.txt ./ kubernetes nats-py pyyaml
#   PYTHON=.venv/bin/python tests/cycle11/run-local.sh
# (the repository's ./src is the baseline 1eab3b9 byte for byte; it is put on PYTHONPATH instead of installing it.) Also needs `helm`.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PY="${PYTHON:-python3}"
export PYTHONPATH="$ROOT/src"
echo ">> source-registry unit + parity + leak + ported-legacy tests"
(cd "$ROOT/services/source-registry" && PYTHONPATH="src:$ROOT/src" "$PY" -W ignore -m unittest discover -s tests -t .)
echo ">> probe-gateway unit + parity tests"
(cd "$ROOT/services/probe-gateway" && PYTHONPATH="src:$ROOT/src" "$PY" -W ignore -m unittest discover -s tests -t .)
echo ">> charts: helm lint/template, routes, RBAC, security context"
(cd "$ROOT" && "$PY" -W ignore -m unittest tests.cycle11.test_charts)
echo ">> baseline tests that cover the same code, unchanged (they need ffmpeg-free parts only; failures here are environment issues)"
(cd "$ROOT" && "$PY" -W ignore -m unittest tests.test_links.LinkSettingsTests tests.test_links.PassphrasePrivacyTests \
  tests.test_inputs.InputEditTests tests.test_inputs.SpreadsheetTests)
echo "all cycle 11 local checks passed"
