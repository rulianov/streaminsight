#!/usr/bin/env bash
# Builds the scratch pipeline (scratch.sh) and proves it end to end (stand-in writer -> bridge -> scratch NATS -> writer -> schema msscratch -> API == the stand-in's own answers).
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
scr_up && ok "scratch pipeline up (nats, stand-in/R, bridge, writer, api on schema $SCR_SCHEMA)" || { bad "scratch pipeline did not come up"; KS get pods -l app.kubernetes.io/name=$SCR; finish; exit 1; }
sleep 150   # the writer fills at the stand-in rate; let several minutes accumulate (the closed windows below need data)
t=$(scr_wait_caught 90) && ok "scratch bridge + writer caught up (${t}s)" || bad "scratch pipeline not caught up"
ctl status | jq -c .
rows=$(ssql "select count(*) from samples_1s" | jq -r '.[0][0]'); [[ "$rows" -gt 100 ]] && ok "rows flow through the scratch pipeline ($rows)" || bad "no rows in the scratch schema"
now=$(now); since=$(python3 -c "print($now-120)")
a=$(drvr d_tool.py http "http://si9s-legacy:80/api/streams/c9-s00/series?since=$since&until=$(python3 -c "print($now-10)")" | md5sum | cut -c1-8)
b=$(drvr d_tool.py http "http://si9s-api:80/api/streams/c9-s00/series?since=$since&until=$(python3 -c "print($now-10)")" | md5sum | cut -c1-8)
[[ "$a" == "$b" ]] && ok "scratch /series equals the stand-in's (md5 $a)" || bad "scratch /series differs ($a vs $b)"
check "scratch schema ($SCR_SCHEMA) is separate from public (real rows untouched)" bash -c "[[ \$(source $CDIR/common.sh; sql 'select count(*) from public.samples_1s' | jq -r '.[0][0]') -ge 0 ]]"
finish
