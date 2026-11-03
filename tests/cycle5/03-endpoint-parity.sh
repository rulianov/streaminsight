#!/usr/bin/env bash
# 6.3/6.4 Endpoint parity L (legacy-core Service) vs P (media-catalog-api Service), run in-cluster: /api/files (incl. meta), /api/capture/download (Range, pcap,
# traversal), /api/capture/meta errors, DELETE validation errors, /api/upload (errors and success). Same status, same body bytes, same headers; P carries
# X-Served-By: media-catalog, L does not. Also metadata round trips L<->P (write-through and import) and the on-demand import.
source "$(dirname "$0")/common.sh"
tools_start; media_ensure || exit 1
LC1="$CAPS/si5-$RUN-c1.ts"; LC2="$CAPS/si5-$RUN-c2.ts"; LC3="$CAPS/si5-$RUN-c3.ts"
jm() { python3 -c "import json,sys;print(json.dumps(dict(zip(['path','title','reference','description'],sys.argv[1:]))))" "$@"; }
# metadata on c1 and c2 through legacy-core directly (as legacy would title a recording); the catalog must import it
for pair in "$LC1|T-one|R-one|first capture" "$LC2|T-two|R-two|second capture"; do IFS='|' read -r p t r d <<<"$pair"
  LX python -c "
import urllib.request,sys,json
rq=urllib.request.Request('http://127.0.0.1:8080/api/capture/meta',data=json.dumps(dict(path=sys.argv[1],title=sys.argv[2],reference=sys.argv[3],description=sys.argv[4])).encode(),headers={'Content-Type':'application/json'})
print(urllib.request.urlopen(rq).status)" "$p" "$t" "$r" "$d" >/dev/null && ok "legacy meta set on $(basename $p)" || bad "legacy meta failed"
done
echo "  waiting up to 15 s for the importer"; for i in $(seq 15); do
  n=$(Tb lib_probe.py "$PSVC" "$LC1" 2>/dev/null | tail -1); [[ "$n" == T-one ]] && break; sleep 1; done
[[ "$n" == T-one ]] && ok "metadata written on L appears in P within the import interval (${i}s)" || bad "metadata not imported (got '$n')"
absorb < <(T parity.py "$LSVC" "$PSVC" "$UP" "$CAPS" "$RUN")
track_file "$UP/capture.ts"
finish
