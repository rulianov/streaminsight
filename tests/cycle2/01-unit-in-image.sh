#!/usr/bin/env bash
# Unit tests inside the deployed image: the baseline PQ tests (unchanged, need ffmpeg) and the pq_service tests
# (store contract + API + worker run against a throwaway schema of the real `pq` database).
source "$(dirname "$0")/common.sh"
check "pq-api deployment is available" K -n "$ING_NS" wait --for=condition=available deploy/pq-api --timeout=60s
out=$(KI exec deploy/pq-api -- python -m unittest discover -s /opt/pq-service/baseline/tests -p test_pq.py 2>&1); rc=$?
echo "$out" | tail -4
[[ $rc -eq 0 ]] && ok "baseline tests/test_pq.py pass unchanged" || bad "baseline PQ tests failed"
out=$(KI exec deploy/pq-api -- sh -c 'cd /opt/pq-service && PQ_TEST_DB_URL="$PQ_DB_URL" python -m unittest discover -s tests -t . 2>&1'); rc=$?
echo "$out" | tail -4
[[ $rc -eq 0 ]] && ok "pq_service unit tests pass (memory fake + real PostgreSQL)" || bad "pq_service unit tests failed"
echo "$out" | grep -q 'skipped' && bad "some pq_service tests were skipped (PostgreSQL not used)" || ok "no skipped tests"
# No leftover test schemas.
n=$(db_sql "SELECT count(*) FROM information_schema.schemata WHERE schema_name LIKE 'test\_%'")
[[ "$n" == "0" ]] && ok "no leftover test_* schemas" || bad "$n leftover test_* schemas in database pq"
finish
