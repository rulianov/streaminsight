#!/usr/bin/env bash
# 7.7 SCTE-35 events through the real JetStream stream EVENTS (the shared NATS is not touched apart from publishing):
#  S1 (4 events incl. one bad CRC) and R1 (real time_signal) analysed on P: message count per analysis == len(result.scte35), data.event equal to
#  result.scte35[i] exactly (key order, timestamp), source_id file:<name>, Nats-Msg-Id and envelope id, JSON schema of both subjects, one
#  analysis.done per analysis including a FAILED one (a file removed after submit), outbox drained, deduplication by Nats-Msg-Id both by a direct
#  re-publish and by re-inserting an outbox row (stream message count unchanged inside the 2 minute window).
# The leftover scratch message of the deployer (ts-analysis/1000000/done, file:e2e.ts) is accounted for: all assertions filter by analysis id.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
SCHEMAS="$ROOT/services/ts-analysis/api/events"
drain() { local i; for ((i=0; i<40; i++)); do [[ "$(db_sql "SELECT count(*) FROM outbox")" == 0 ]] && return 0; sleep 1; done; return 1; }
check_one() { # label analysis-id
  nats_tool dump 'si.v1.>' > "$W/dump.jsonl"
  curl -s "$P/api/analysis/$2" > "$W/detail.$2"
  out=$(python3 -I "$CDIR/events_check.py" "$W/dump.jsonl" "$2" "$W/detail.$2"); rc=$?; echo "  $out" | head -6
  (( rc == 0 )) && ok "$1: event count, data.event equality (order, timestamp), source_id, Nats-Msg-Id, envelope id, analysis.done" || bad "$1: event check failed"
}
si0=$(nats_tool info); m0=$(echo "$si0" | jq .messages); seq0=$(echo "$si0" | jq .last_seq); echo "  EVENTS before: $m0 messages, last_seq $(echo "$si0" | jq .last_seq)"
# ---- S1 ----
s1=$(analyze P "$S1"); wait_analysis P "$s1" && ok "S1 analysis $s1 complete" || bad "S1 not complete"; tdone=$(date +%s)
drain && ok "outbox drained (all rows published and deleted)" || bad "outbox not drained: $(db_sql "SELECT count(*), max(attempts) FROM outbox")"
check_one "S1" "$s1"
nats_tool dump 'si.v1.scte35.event' | jq -c 'select((.data|fromjson|.data.analysis_id)=='$s1')|.data|fromjson' > "$W/s1.events"
python3 -I "$CDIR/schema_check.py" "$SCHEMAS/scte35.event.schema.json" < "$W/s1.events" | tee "$W/sc1" | head -3; grep -q ' 0 violations' "$W/sc1" && ok "S1 scte35.event envelopes match scte35.event.schema.json" || bad "S1 envelope schema violations"
nats_tool dump 'si.v1.analysis.done' | jq -c 'select((.data|fromjson|.data.analysis_id)=='$s1')|.data|fromjson' > "$W/s1.done"
python3 -I "$CDIR/schema_check.py" "$SCHEMAS/analysis.done.schema.json" < "$W/s1.done" | tee "$W/sc2" | head -3; grep -q '^1 documents, 0 violations' "$W/sc2" && ok "S1 analysis.done matches analysis.done.schema.json" || bad "S1 done schema"
echo "  sample event: $(head -1 "$W/s1.events" | jq -c '{schema,v,id,ts,source_id,producer,data:{origin:.data.origin,analysis_id:.data.analysis_id,command:.data.event.command,crc_ok:.data.event.crc_ok}}')"
[[ "$(jq -s -c '[.[].data.event.crc_ok]|map(select(.==false))|length' "$W/s1.events")" == 1 ]] && ok "the bad-CRC event is published too (crc_ok false, unchanged)" || bad "bad CRC event missing"
# ---- deduplication (inside the 2 minute window) ----
elapsed=$(( $(date +%s) - tdone )); echo "  seconds since S1's events were published: $elapsed (duplicate window 120 s)"
before=$(nats_tool info | jq .messages)
msg=$(nats_tool dump 'si.v1.scte35.event' | jq -c 'select((.data|fromjson|.data.analysis_id)=='$s1')' | head -1); mid=$(echo "$msg" | jq -r '.headers["Nats-Msg-Id"]'); payload=$(echo "$msg" | jq -r .data)
ack=$(nats_tool publish-dup si.v1.scte35.event "$mid" "$payload"); echo "  direct re-publish of $mid: $ack"
after=$(nats_tool info | jq .messages)
(( elapsed < 100 )) && [[ "$(echo "$ack" | jq .duplicate)" == true && "$before" == "$after" ]] && ok "direct re-publish with the same Nats-Msg-Id is a duplicate: PubAck duplicate=true, stream messages unchanged ($before)" || bad "dedupe: ack $ack, messages $before -> $after, elapsed $elapsed s"
msg2=$(nats_tool dump 'si.v1.scte35.event' | jq -c 'select((.data|fromjson|.data.analysis_id)=='$s1')' | sed -n 2p); mid2=$(echo "$msg2" | jq -r '.headers["Nats-Msg-Id"]')
db_sql "INSERT INTO outbox (subject, msg_id, payload) VALUES ('si.v1.scte35.event', %s, %s)" "$mid2" "$(echo "$msg2" | jq -r .data)" >/dev/null
drain && ok "re-inserted outbox row ($mid2) was published by the API and deleted" || bad "re-inserted row not drained"
after2=$(nats_tool info | jq .messages); elapsed=$(( $(date +%s) - tdone ))
(( elapsed < 115 )) && [[ "$after2" == "$before" ]] && ok "outbox re-publish within the window did not add a message (messages $before -> $after2, ${elapsed}s after the original)" || bad "outbox dedupe: messages $before -> $after2 (elapsed $elapsed s)"
# ---- R1 ----
r1_ensure || bad "no R1 recording"; r1=$(analyze P "$R1")
wait_analysis P "$r1" && ok "R1 analysis $r1 complete" || bad "R1 not complete"; drain || bad "outbox not drained after R1"
check_one "R1 (real SCTE-35)" "$r1"
# ---- a failed analysis: the file disappears after the submit (KEDA paused so that the worker starts later) ----
KI exec deploy/legacy-core -c legacy-core -- sh -c "cp $RAND $UP/si6-vanish.ts"
pause_sj; sleep 1
f=$(analyze P "$UP/si6-vanish.ts"); KI exec deploy/legacy-core -c legacy-core -- rm -f "$UP/si6-vanish.ts"; unpause_all
wait_analysis P "$f" 120; rc=$?; [[ $rc == 1 ]] && ok "analysis $f of a vanished file ends failed" || bad "vanished-file analysis ended rc=$rc ($(analysis_doc P "$f" | jq -c '{status,error}'))"
drain; err=$(analysis_doc P "$f" | jq -r .error)
exp=$(KI exec deploy/legacy-core -c legacy-core -- python -c "
from streamscope.worker import run_job
try: run_job('analyze', {'path': '$UP/si6-vanish.ts'}, None)
except Exception as e: print(str(e))" 2>/dev/null)
echo "  error text on P:      $err"; echo "  legacy run_job error: $exp"
[[ -n "$exp" && "$err" == "$exp" ]] && ok "failure text equals the monolith's run_job error for the same missing file" || bad "failure text differs"
doc=$(analysis_doc P "$f"); [[ "$(echo "$doc" | jq -c '[.status,.result]')" == '["failed",null]' ]] && ok "failed detail: status failed, result null" || bad "failed detail: $(echo "$doc" | jq -c '[.status,.result]')"
lst=$(list_row "$f" P); [[ "$(echo "$lst" | jq -c '[.status,(.error|length>0),has("progress")]')" == '["failed",true,false]' ]] && ok "failed row in the list: status failed, error set, no progress key" || bad "failed list row: $lst"
check_one "failed analysis" "$f"
a=$(curl -s "$P/api/analysis/$f/psi.xml"); b=$(curl -s "$L/api/analysis/999999999/psi.xml"); [[ "$a" == "$b" && "$a" == *"no PSI/SI sections stored"* ]] && ok "PSI of a failed service analysis: legacy text ($a)" || bad "PSI of failed: $a"
nats_tool dump 'si.v1.analysis.done' | jq -c 'select((.data|fromjson|.data.analysis_id)=='$f')|.data|fromjson' | python3 -I "$CDIR/schema_check.py" "$SCHEMAS/analysis.done.schema.json" | head -2
# ---- totals ----
nats_tool dump 'si.v1.>' > "$W/all.jsonl"
# (messages from before this run are excluded: the deployer's scratch message ts-analysis/1000000/done and this suite's own first manual run reused id 1000000 hours apart, outside the duplicate window)
jq -c --argjson s "$seq0" 'select(.seq>$s)' "$W/all.jsonl" > "$W/new.jsonl"
dups=$(jq -r '.headers["Nats-Msg-Id"]' "$W/new.jsonl" | sort | uniq -d | wc -l | tr -d ' '); [[ "$dups" == 0 ]] && ok "no Nats-Msg-Id appears twice among the $(wc -l < "$W/new.jsonl" | tr -d ' ') messages of this run" || bad "$dups duplicated message ids"
jq -c 'select(.subject=="si.v1.analysis.done")|(.data|fromjson|.data.analysis_id)' "$W/new.jsonl" | sort | uniq -d | grep -q . && bad "an analysis has two done messages" || ok "one analysis.done per analysis id (S1, R1, failed)"
[[ "$(jq -c 'select(.subject=="si.v1.analysis.done")' "$W/new.jsonl" | wc -l | tr -d ' ')" == 3 ]] && ok "exactly 3 analysis.done messages in this run (3 analyses)" || bad "done messages in this run: $(jq -c 'select(.subject=="si.v1.analysis.done")' "$W/new.jsonl" | wc -l)"
[[ "$(jq -c 'select(.subject=="si.v1.scte35.event")' "$W/new.jsonl" | wc -l | tr -d ' ')" == 5 ]] && ok "exactly 5 scte35.event messages in this run (4 for S1, 1 for R1, 0 for the failed one)" || bad "scte35 messages in this run: $(jq -c 'select(.subject=="si.v1.scte35.event")' "$W/new.jsonl" | wc -l)"
[[ "$(db_sql "SELECT count(*) FROM outbox")" == 0 ]] && ok "outbox empty at the end" || bad "outbox rows left"
pf_n=0; for p in $(api_pods); do pf_n=$((pf_n + $(KI logs "pod/$p" 2>/dev/null | grep -c 'outbox.publish_failed'))); done
[[ "$pf_n" == 0 ]] && ok "no outbox.publish_failed in the API logs" || bad "$pf_n outbox.publish_failed lines in the API logs"
finish
