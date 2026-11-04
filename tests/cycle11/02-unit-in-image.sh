#!/usr/bin/env bash
# G1: the unit suites of both services run INSIDE the deployed images; baseline tests of the same code run unchanged.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
out=$(KS exec si11-drv -- sh -c 'cd /opt/source-registry && PYTHONPATH=src:baseline/src timeout 900 python -W ignore -m unittest discover -s tests -t . 2>&1 | tail -4')
echo "$out" | sed 's/^/  /'
n=$(echo "$out" | sed -n 's/^Ran \([0-9]*\) tests.*/\1/p'); echo "$out" | grep -q '^OK' && ok "source-registry unit/parity/leak/ported-legacy tests in the image ($n tests; chart/CRD tests need deploy/ and skip in the image)" || bad "source-registry tests: $out"
out=$(KS exec si11-drv -- sh -c 'cd /opt/source-registry/baseline && PYTHONPATH=/opt/source-registry/baseline/src python -W ignore -m unittest tests.test_links.LinkSettingsTests tests.test_links.PassphrasePrivacyTests tests.test_inputs.InputEditTests tests.test_inputs.SpreadsheetTests 2>&1 | tail -3')
echo "$out" | sed 's/^/  /'; echo "$out" | grep -q '^OK' && ok "baseline test_inputs/test_links (unchanged) pass" || bad "baseline tests: $out"
pod=$(KS get pod -l app.kubernetes.io/name=probe-gateway -o jsonpath='{.items[0].metadata.name}')
dir=$(KS exec "$pod" -- sh -c 'ls -d /opt/probe-gateway 2>/dev/null')
out=$(KS exec "$pod" -- sh -c "cd /opt/probe-gateway && PYTHONPATH=src:baseline/src timeout 600 python -W ignore -m unittest discover -s tests -t . 2>&1 | tail -4")
echo "$out" | sed 's/^/  /'; n=$(echo "$out" | sed -n 's/^Ran \([0-9]*\) tests.*/\1/p'); echo "$out" | grep -q '^OK' && ok "probe-gateway unit/parity tests in the image ($n tests)" || bad "probe-gateway tests: $out"
finish
