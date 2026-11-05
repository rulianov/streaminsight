#!/usr/bin/env bash
# Builds the scratch pipeline (scratch.sh) and the reference pod R; proves the scratch path end to end (writer -> bridge -> NATS -> ingest -> scratch schema -> API).
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
scr_up && ok "scratch pipeline up (nats, legacy stand-in, bridge, ingest, api on schema $SCR_SCHEMA)" || { bad "scratch pipeline did not come up"; KS get pods -l app.kubernetes.io/name=$SCR; finish; exit 1; }
scr_ref_up && ok "reference pod si8s-ref up" || bad "si8s-ref"
sleep 25
t=$(scr_wait_caught 90) && ok "scratch bridge + service caught up (${t}s)" || bad "scratch pipeline not caught up"
sc_ctl status | jq -c .
drv d_tool.py http http://si8s-api/v1/scte35/stats | jq -c .
n=$(drvr d_tool.py http "http://si8s-legacy/api/scte35?limit=10000" | jq length); m=$(drvr d_tool.py http "http://si8s-api/api/scte35?limit=10000" | jq length)
echo "  rows legacy stand-in $n, scratch service $m"
[[ "$m" -gt 10 ]] && ok "rows flow through the scratch pipeline ($m)" || bad "no rows in the scratch service"
check "scratch schema ($SCR_SCHEMA) is separate from public (real rows untouched)" bash -c "[[ \$(source $CDIR/common.sh; KS exec si8-drv -- python -c \"import os,psycopg;c=psycopg.connect(os.environ['SC_DB_URL']);print(c.execute('select count(*) from public.scte35').fetchone()[0])\") -ge 4000 ]]"
finish
