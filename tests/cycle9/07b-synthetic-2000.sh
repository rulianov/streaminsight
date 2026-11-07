#!/usr/bin/env bash
# G9 (synthetic): 2,000 sources x 1 Hz for 30 min after a 5 min warm-up on the SCRATCH pipeline: test-only NATS pod (own JetStream, stream TELEMETRY 10 min / 768 MiB), scratch writer on schema msscratch
# in the shared PostgreSQL (about 2 GB of scratch rows, dropped afterwards, about 40 minutes). Pass: lag p99 < 5 s, max < 5 s, 0 lost rows (3.6 M), writer cpu/memory recorded, /series 24 h p95 of one synthetic
# source < 2 s during the load. NEEDS THE USER'S APPROVAL (design 11, Q5): I_HAVE_USER_APPROVAL=q5 tests/cycle9/07b-synthetic-2000.sh
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
need_approval q5 "the synthetic 2,000-source load (a test-only NATS pod and about 2 GB of scratch rows in the shared PostgreSQL for about 40 minutes)"
tools_up || { bad tools; finish; exit 1; }
SCR_SOURCES=1 scr_up || { bad "scratch up"; finish; exit 1; }
ctl "rate?n=0.0001" >/dev/null; KS delete pod si9s-bridge --wait=true >/dev/null            # the stand-in's own rows would pollute the count: the bridge is not needed here
KS exec si9-drv -- sh -c 'echo started' >/dev/null
NATS=nats://si9s-nats:4222; SRC=2000; WARM=300; RUN=1800
df=$(KS exec si9-drv -- df -P /tmp | awk 'NR==2{print $5}'); echo "  tools pod fs: $df"
bg_start synth d_synth.py load $NATS --sources $SRC --seconds $((WARM+RUN)) --rate 1.0 --prefix synth-
sleep $WARM
echo "  warm-up done, measuring $RUN s"
fault_begin synthetic
(retry KS top pod si9s-writer --no-headers; PGP=$(KS get pod -n $DATA_NS -l cnpg.io/cluster=si-pg,cnpg.io/instanceRole=primary -o name | head -1); echo "$PGP") | sed 's/^/  start: /'
bg_start series d_load.py rps si9s-api:80 "/api/streams/synth-0000/series?seconds=86400" 0.2 $((RUN-60))
bg_wait synth $((WARM+RUN+120)) || bad "generator did not finish"
bg_wait series 120
bg_out synth | tail -3
retry KS top pod si9s-writer --no-headers | sed 's/^/  end: /'
retry K -n $DATA_NS top pod -l cnpg.io/cluster=si-pg --no-headers | sed 's/^/  pg: /'
sleep 20
sent=$(bg_out synth | grep '"done"' | jq -r .sent)
ip=$(KS get pod si9s-writer -o jsonpath='{.status.podIP}')
drv_checks d_lag.py "$ip:8080" --p99 5 --max 5 --expect-rows "$sent" --schema msscratch --prefix synth-
bg_out series | tail -1 | sed 's/^/  series: /'
p95=$(bg_out series | tail -1 | sed "s/'/\"/g" | jq -r .p95 2>/dev/null); [[ -n "$p95" && "$(python3 -c "print(1 if float('$p95')<2 else 0)")" == 1 ]] && ok "/series 24 h p95 < 2 s during the load ($p95)" || bad "series p95 $p95"
sz=$(ssql "select pg_size_pretty(sum(pg_total_relation_size(c.oid))) from pg_class c join pg_namespace n on n.oid=c.relnamespace where n.nspname='msscratch'" | jq -r '.[0][0]'); echo "  scratch schema size: $sz"
fault_end
scr_down && ok "scratch objects and schema msscratch removed (the 2 GB are gone)" || bad "scratch cleanup"
finish
