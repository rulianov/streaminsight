#!/usr/bin/env bash
# 6.5 Queue-full parity. A burst of 5 align requests (distinct search_s, fresh per run so no cache hit) sent in parallel:
# exactly 4 are accepted (202) and 1 is refused with 400 {"error":"Media analysis queue is full; wait for an existing job"}
# on BOTH legacy-core and media-batch. Re-posting an accepted request returns its doc, not the error. Second run on M with
# the media ScaledJob paused: the limit counts queued rows (nothing runs). The 150 s pair keeps each job busy for ~10-20 s.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
FULL='{"error":"Media analysis queue is full; wait for an existing job"}'
base_s=$(python3 -c "import random;print(40+random.randint(0,4000)/100)")      # 40.00 .. 80.00, fresh per run
burst() { # side tag -> files $W/<tag>.<i>.code/.body, keys appended to the track file
  local side="$1" tag="$2" i s
  for i in 1 2 3 4 5; do
    s=$(python3 -c "print(round($base_s + $i*0.001 + ${3:-0}, 3))")
    ( curl -s --max-time 60 -X POST -H 'Content-Type: application/json' -d "{\"a\":\"$LGA\",\"b\":\"$LGB\",\"search_s\":$s}" -o "$W/$tag.$i.body" -w '%{http_code}' "$(base_of "$side")/api/media/align" > "$W/$tag.$i.code"
      k=$(jq -r '.key // empty' "$W/$tag.$i.body" 2>/dev/null); [[ -n "$k" ]] && track "$side" "$k" ) &
  done; wait
}
summarise() { # tag -> "202=n 400=m"
  local i; for i in 1 2 3 4 5; do cat "$W/$1.$i.code"; echo; done | sort | uniq -c | awk '{printf "%s=%s ", $2, $1}'
}
check_burst() { # label tag
  local s; s=$(summarise "$2")
  [[ "$s" == "202=4 400=1 " ]] && ok "$1: 4 x 202 and 1 x 400 ($s)" || bad "$1: got $s"
  local i full=0; for i in 1 2 3 4 5; do [[ "$(cat "$W/$2.$i.code")" == 400 && "$(jq -c . "$W/$2.$i.body")" == "$FULL" ]] && full=$((full+1)); done
  [[ $full -eq 1 ]] && ok "$1: the refusal text is exactly: $FULL" || bad "$1: refusal text/count wrong (matches: $full)"
}
for side in L M; do
  # wait until the side is idle (no queued/running media jobs): legacy keeps jobs in memory, so just give it a moment
  burst $side "$side" 0
  check_burst "workers running, $side" "$side"
  # re-post an accepted request while it is active: its doc, not the error
  i=1; while [[ "$(cat "$W/$side.$i.code")" != 202 ]]; do i=$((i+1)); done
  s=$(python3 -c "print(round($base_s + $i*0.001, 3))")
  r=$(curl -s -w ' %{http_code}' -X POST -H 'Content-Type: application/json' -d "{\"a\":\"$LGA\",\"b\":\"$LGB\",\"search_s\":$s}" "$(base_of $side)/api/media/align")
  [[ "$r" == *'"task":"align"'*' 202' && "$r" != *"queue is full"* ]] && ok "$side: re-post of an active request returns its doc (202)" || bad "$side: re-post answered: $r"
done
# Second run on M, ScaledJob paused: wait for the first burst to drain (4 jobs at ~10-20 s each) so the count starts at 0
echo "waiting for the media-batch queue to drain..."
for ((i=0; i<400; i++)); do n=$(db_sql "SELECT count(*) FROM jobs WHERE task IN ('align','captions') AND status IN ('queued','running')"); [[ "$n" == 0 ]] && break; sleep 3; done
[[ "$n" == 0 ]] && ok "M queue drained after the burst" || bad "M queue did not drain ($n active)"
pause_sj media-batch-worker; sleep 2
burst M MP 0.1
check_burst "ScaledJob paused, M" MP
q=$(db_sql "SELECT count(*) FROM jobs WHERE task='align' AND status='queued'"); [[ "$q" == 4 ]] && ok "M: 4 rows are queued (the limit counts queued rows, none is running)" || bad "M: queued rows = $q"
[[ "$(active_jobs media-batch-worker)" == 0 ]] && ok "M: no worker Job while paused" || bad "M: a worker Job exists while paused"
# unpause: the 4 queued jobs run (sequentially, max 1 worker) and complete; the 5th (refused) never existed
unpause_sj media-batch-worker
echo "waiting for the 4 queued M jobs..."
for ((i=0; i<600; i++)); do n=$(db_sql "SELECT count(*) FROM jobs WHERE task='align' AND status IN ('queued','running')"); [[ "$n" == 0 ]] && break; sleep 3; done
c=$(db_sql "SELECT count(*) FROM jobs WHERE task='align' AND status='complete'"); [[ "$n" == 0 && "$c" -ge 4 ]] && ok "M: the queued jobs ran after unpausing ($c complete)" || bad "M: queued jobs did not finish (active=$n complete=$c)"
# the legacy side drains by itself; wait so it is idle for the next tests
for ((i=0; i<200; i++)); do
  n=0; for k in $(awk '$1=="L"{print $2}' "$TRACK_FILE"); do s=$(job_status L "$k"); [[ "$s" == queued || "$s" == running ]] && n=$((n+1)); done
  [[ $n -eq 0 ]] && break; sleep 3; done
[[ $n -eq 0 ]] && ok "L queue drained" || bad "L queue still busy ($n)"
finish
