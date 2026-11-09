#!/usr/bin/env bash
# Remove everything the gates created: the scratch releases, the stubs, the driver, the scratch KV buckets, the scratch schemas and the namespace. The MAIN releases are untouched.
source "$(dirname "$0")/common.sh"
KC delete livesource --all --ignore-not-found >/dev/null 2>&1
KI delete pod si15-udp --ignore-not-found >/dev/null 2>&1
drv kv-delete >/dev/null 2>&1
KC exec si15-drv -- python -c "
import os,psycopg
c=psycopg.connect(os.environ['HS_DB_URL'],autocommit=True)
for s in ('hs15scratch','c15notify'): c.execute('DROP SCHEMA IF EXISTS '+s+' CASCADE')" >/dev/null 2>&1 && ok "scratch schemas dropped" || bad "scratch schemas not dropped (driver pod gone?)"
helm uninstall notification-service-c15 -n "$SCR" >/dev/null 2>&1; helm uninstall "$REL" -n "$SCR" >/dev/null 2>&1; K delete ns "$SCR" --wait=false >/dev/null 2>&1; ok "scratch namespace deleted"
check "main health-service untouched (>= 2 ready)" bash -c "[[ \$(kubectl -n $ING get deploy $MAIN -o jsonpath='{.status.readyReplicas}') -ge 2 ]]"
check "main node-agent untouched" bash -c "[[ \$(kubectl -n $ING get ds $AGENT -o jsonpath='{.status.numberReady}') == \$(kubectl -n $ING get ds $AGENT -o jsonpath='{.status.desiredNumberScheduled}') ]]"
finish
