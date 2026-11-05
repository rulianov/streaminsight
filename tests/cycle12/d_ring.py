"""D1 helper: three buffer captures (analyze=false) of the synthetic source; prints sizes and the mean; deletes the files again. Usage: d_ring.py caps <source id>"""
import sys
sys.path.insert(0, "/work")
from lib12 import *
import urllib.parse
CAT = "http://media-catalog-api.streaminsight-ingest.svc"
SID = sys.argv[2]
sizes, secs = [], []
for i in range(3):
    s, h, d, ms = http_get(G, "/api/capture", method="POST", body=json.dumps({"stream_id": SID, "analyze": False}).encode(), headers={"Content-Type": "application/json"}, timeout=60)
    p = json.loads(d)["path"]
    s, h, c, ms2 = http_get(CAT, f"/v1/files/content?path={urllib.parse.quote(p)}", timeout=60)
    sizes.append(len(c))
    # duration from PCR span (first/last PCR on any PID with adaptation field PCR flag)
    pcrs = []
    for k in range(0, len(c) - 188, 188):
        pk = c[k:k + 188]
        if pk[0] == 0x47 and (pk[3] & 0x20) and pk[4] >= 7 and (pk[5] & 0x10):
            pcrs.append(((pk[6] << 25) | (pk[7] << 17) | (pk[8] << 9) | (pk[9] << 1) | (pk[10] >> 7)) / 90000.0)
    secs.append(round(pcrs[-1] - pcrs[0], 2) if len(pcrs) > 2 else None)
    for _ in range(10):
        s2, _h, r, _ms = http_get(CAT, "/api/capture", method="DELETE", body=json.dumps({"path": p}).encode(), headers={"Content-Type": "application/json"})
        if s2 == 200:
            break
        r = r  # 400 while the analysis-free capture is still being released: retry
        time.sleep(1)
    time.sleep(2)
print(f"SIZES {sizes} MEAN {sum(sizes) / 3:.0f} SECONDS {secs}")
