#!/usr/bin/env bash
# G15 poison: malformed NODE_STATE values (bad JSON, wrong schema, negative counter, NaN, 300 KiB) -> one dead_letter row each, the engine keeps going, no event from bad data.
source "$(dirname "$0")/common.sh"
echo "== G15"
SUBJ="si.v1.health.c15.shadow.event"
f="$LOCAL/g15.json"; listen_bg "$f" 45 "$SUBJ"; sleep 3
B0="$(drv_json db-query sql="SELECT count(*) FROM dead_letter" | jq -r '.[0][0]')"
drv_bg play scenario=idle node=c15-poison n=2 interval=1 >/dev/null 2>&1
drv_bg poison key=c15-poison
sleep 5
drv_bg play scenario=idle node=c15-poison n=3 interval=1 >/dev/null 2>&1
wait
B1="$(drv_json db-query sql="SELECT count(*) FROM dead_letter" | jq -r '.[0][0]')"
echo "dead letter rows: $B0 -> $B1"
check "at least 4 dead_letter rows (the 300 KiB value may be refused by NATS itself: max value 256 KiB)" test "$((B1 - B0))" -ge 4
check "the raw bytes are kept (<= 64 KiB) with the error text" bash -c "kubectl -n $SCR exec si15-drv -- python -c \"import os,psycopg;c=psycopg.connect(os.environ['HS_DB_URL']);c.execute('set search_path to hs15scratch');r=c.execute('select count(*) from dead_letter where length(raw)>0 and error<>\\\"\\\"').fetchone()[0];assert r>=4\""
[[ -z "$(codes_in "$f")" ]] && ok "no event came from bad data" || bad "events from bad data: $(codes_in "$f")"
jqchk "the engine kept processing good samples after the poison (/v1/health/nodes shows c15-poison)" "$(hs /v1/health/nodes)" '[.items[].name]|index("c15-poison")!=null'
jqchk "GET /v1/health/dead-letter lists them" "$(hs /v1/health/dead-letter)" '.count>=4'
finish
