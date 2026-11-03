#!/usr/bin/env bash
# 6.7 / risk 2: concurrent index builds of the SAME file by both replicas on the shared NFS index/ (X-SI-Hop bypasses the affinity so
# both replicas build at once, which is what a proxy worker + an API replica do). build_frame_index writes non-atomically
# (media.py:844): a reader can see a half-written file -> JSONDecodeError -> 400 once. Records status codes; the verdict is that
# (1) every request is 200 or the documented transient 400, (2) a retry always gives 200, (3) the final index equals legacy's,
# (4) no replica crashes or stays wedged. Also the same without the bypass (affinity on): never an error.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure; pods_pf_start || { bad "pod port-forwards"; finish; exit 1; }
W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
race() { # file hop(0|1) n_per_pod  -> writes statuses to $W/race
  local e; e=$(urlenc "$1"); rm -f "$W"/race.*
  local i pids=""
  for i in $(seq "$3"); do
    for b in "$PA" "$PB"; do
      ( curl -s -o "$W/race.$RANDOM$i" -w '%{http_code} %{time_total}\n' --max-time 300 ${2:+-H "X-SI-Hop: $2"} "$b/api/media/index?path=$e&stream=0" >> "$W/race.codes" ) &
      pids="$pids $!"
    done
  done
  wait $pids          # only the requests: a bare `wait` would also wait for the kubectl port-forward jobs of this shell forever
}
tot400=0; totreq=0; badfinal=0
for f in "$LONGA" "$LONGB" "$PROGB"; do
  KI exec deploy/legacy-core -c legacy-core -- touch "$f"; rm -f "$W/race.codes"
  race "$f" 1 4
  n=$(wc -l < "$W/race.codes"); c200=$(grep -c '^200' "$W/race.codes"); c400=$(grep -c '^400' "$W/race.codes"); other=$((n-c200-c400))
  echo "  $(basename "$f") hop-bypass race: $n requests: 200 x$c200, 400 x$c400, other x$other; slowest $(sort -k2 -n "$W/race.codes" | tail -1 | cut -d' ' -f2) s"
  tot400=$((tot400+c400)); totreq=$((totreq+n))
  (( other == 0 )) || bad "$(basename "$f"): unexpected status codes: $(cut -d' ' -f1 "$W/race.codes" | sort | uniq -c | tr '\n' ' ')"
  e=$(urlenc "$f"); r1=$(code "$PA/api/media/index?path=$e&stream=0" -H 'X-SI-Hop: 1'); r2=$(code "$PB/api/media/index?path=$e&stream=0" -H 'X-SI-Hop: 1')
  [[ "$r1" == 200 && "$r2" == 200 ]] && ok "$(basename "$f"): retry after the race is 200 on both replicas" || { bad "$(basename "$f"): retry $r1/$r2"; badfinal=1; }
  fetch "$L" "/api/media/index?path=$e&stream=0" "$W/l" >/dev/null; fetch "$PA" "/api/media/index?path=$e&stream=0" "$W/a" -H 'X-SI-Hop: 1' >/dev/null
  cmp -s "$W/l.body" "$W/a.body" && ok "$(basename "$f"): index after the race equals legacy's byte for byte" || { bad "$(basename "$f"): index after the race differs from legacy"; badfinal=1; }
  # without the bypass (affinity on) a fresh key is built once, by the owner
  KI exec deploy/legacy-core -c legacy-core -- touch "$f"; rm -f "$W/race.codes"; race "$f" "" 4
  c200=$(grep -c "^200" "$W/race.codes"); n=$(wc -l < "$W/race.codes" | tr -d " ")
  [[ "$c200" == "$n" ]] && ok "$(basename "$f"): 8 concurrent requests through affinity: all 200 (single builder)" || bad "$(basename "$f"): affinity race: $(cut -d' ' -f1 "$W/race.codes" | sort | uniq -c | tr '\n' ' ')"
done
echo "  RACE RESULT: $tot400 of $totreq bypass-race requests answered 400 (transient JSONDecodeError window); legacy has the same window"
KI get pods -l app.kubernetes.io/component=api -o jsonpath='{range .items[*]}{.metadata.name} restarts={.status.containerStatuses[0].restartCount}{"\n"}{end}'
n=$(KI get pods -l app.kubernetes.io/component=api -o jsonpath='{range .items[*]}{.status.containerStatuses[0].restartCount}{"\n"}{end}' | awk '{s+=$1} END{print s+0}'); [[ "$n" == 0 ]] && ok "no API restarts during the race" || bad "API restarts: $n"
finish
