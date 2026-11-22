#!/bin/sh
# cycle 24 stress: monolith with its cache on the small disk image + tests/cycle24/stress.py
S=${C24_SCRATCH:?scratch dir with media/, mnt/ (small disk) and py (python with src on the path)}
W=$(cd "$(dirname "$0")/../.." && pwd)
PORT=${PORT:-18241}
RUN=${RUN:-w3}
rm -rf "$S/$RUN" "$S/mnt/cache" "$S/mnt/ballast.bin"
"$S/py" "$W/tests/cycle24/ui/run_local.py" "$S/$RUN" --port "$PORT" --cache-dir "$S/mnt/cache" --media "$S/media" \
  --media-dir "$S/media" > "$S/$RUN.log" 2>&1 &
APP=$!
sleep 8
"$S/py" "$W/tests/cycle24/stress.py" --base "http://127.0.0.1:$PORT" --media "$S/media" --mount "$S/mnt" \
  --db "$S/$RUN/streamscope.db" --seconds "${SECONDS_A:-240}" --udp-port 51240 --out "$S/stress-report-$RUN.json"
RC=$?
kill $APP
pkill -f "streamscope.app --config $S/$RUN/config.json"
echo "stress exit $RC"
exit $RC
