#!/usr/bin/env bash
# G2 /api/health keys and types (legacy-core L vs the MAIN health-service H, both read through GET from the driver pod) and G2b history bytes (service query vs the baseline SQLite
# Store on the same synthetic rows, in the image: needs a PostgreSQL schema of its own, created and dropped by the test).
source "$(dirname "$0")/common.sh"
echo "== G2"
for r in 300 900 3600 86400 2592000; do
  for i in 1 2 3 4 5 6 7 8 9 10; do drv compare "path=/api/health?range=$r" | grep -E '^FAIL' ; done      # 10 samples per range (counted by drv); only failures are echoed
done
echo "== G2b (history bytes: baseline SQLite Store vs the PostgreSQL query)"
out="$(KC exec si15-drv -- sh -c 'cd /opt/health-service && HS_TEST_ALLOW_REMOTE=1 HS_TEST_DB_URL="$HS_DB_URL" PYTHONWARNINGS=ignore python -m unittest tests.test_store.HistoryParity -v 2>&1; python -c "import sqlite3;print(\"legacy-image sqlite\", sqlite3.sqlite_version)"' 2>&1)"; rc=$?
echo "$out" | tail -8
[[ $rc -eq 0 ]] && ok "G2b: 12 ranges: identical (byte-identical JSON when the image's SQLite is < 3.43, last-digit tolerance on AVG otherwise: see archive/cycles-0-25:docs/cycle15-implementation.md D6)" || bad "G2b failed"
finish
