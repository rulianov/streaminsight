#!/usr/bin/env bash
# Local (no cluster, no registry, no real NATS server) checks for cycle 12: probe-worker, probe-gateway 1.1.0 and media-catalog 1.1.0 unit suites,
# the cross-service wire tests, the chart/fixture checks and the baseline tests that cover the reused code. Needs a Python >= 3.11 with the baseline
# dependencies, nats-py, PyYAML and (for the fixture/charts) `helm`; media-catalog needs PostgreSQL through CAT_TEST_DB_URL or the `pgserver` package. e.g.
#   python3.12 -m venv .venv && .venv/bin/pip install -c services/probe-worker/constraints.txt numpy srt defusedxml psutil openpyxl xlrd xlwt nats-py pyyaml \
#       kubernetes "psycopg[binary]" pgserver
#   PYTHON=.venv/bin/python tests/cycle12/run-local.sh
# The repository's ./src is the baseline 1eab3b9 byte for byte; it is put on PYTHONPATH instead of installing it.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PY="${PYTHON:-python3}"
echo ">> probe-worker unit + wire + runtime tests (fake NATS server, real UDP and a spawned receiver child)"
(cd "$ROOT/services/probe-worker" && PYTHONPATH="src:$ROOT/src:$ROOT/services/source-registry/src" "$PY" -W ignore -m unittest discover -s tests -t .)
echo ">> probe-gateway 1.1.0 unit tests (F-G1, /v1/in-use)"
(cd "$ROOT/services/probe-gateway" && PYTHONPATH="src:$ROOT/src" "$PY" -W ignore -m unittest discover -s tests -t .)
echo ">> media-catalog 1.1.0 unit tests (optional source in PUT /v1/files/meta; parity unchanged)"
(cd "$ROOT/services/media-catalog" && PYTHONPATH="src:$ROOT/src" "$PY" -W ignore -m unittest discover -s tests -t .)
echo ">> cycle 12: fixture, charts, gateway <-> probe on the wire"
(cd "$ROOT" && PYTHONPATH="src:services/probe-gateway/src:services/probe-worker/src" "$PY" -W ignore -m unittest tests.cycle12.test_fixture tests.cycle12.test_charts \
  tests.cycle12.test_gateway_probe_e2e)
echo ">> cycle 11 charts still render (probe-gateway appVersion moved to 1.1.0)"
(cd "$ROOT" && PYTHONPATH="src" "$PY" -W ignore -m unittest tests.cycle11.test_charts)
echo ">> baseline tests that cover the reused code, unchanged"
(cd "$ROOT/tests" && PYTHONPATH="$ROOT/src" "$PY" -W ignore -m unittest test_features)
echo "all cycle 12 local checks passed"
