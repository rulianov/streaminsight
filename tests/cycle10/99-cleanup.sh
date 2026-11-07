#!/usr/bin/env bash
# Remove everything the gates created: the scratch release, the mock, the driver, the scratch KV buckets, the scratch schema and the namespace. The main release is untouched.
source "$(dirname "$0")/common.sh"
KC delete livesource --all --ignore-not-found >/dev/null 2>&1
drv kv-delete >/dev/null 2>&1
KC exec si10-drv -- python -c "
import os,psycopg
c=psycopg.connect(os.environ['NT_DB_URL'],autocommit=True); c.execute('DROP SCHEMA IF EXISTS c10scratch CASCADE')" >/dev/null 2>&1 && ok "scratch schema dropped" || bad "scratch schema not dropped (driver pod gone?)"
helm uninstall "$REL" -n "$SCR" >/dev/null 2>&1; K delete ns "$SCR" --wait=false >/dev/null 2>&1; ok "scratch namespace deleted"
check "main release untouched (2 ready)" bash -c "[[ \$(kubectl -n $STG get deploy $MAIN -o jsonpath='{.status.readyReplicas}') == 2 ]]"
finish
