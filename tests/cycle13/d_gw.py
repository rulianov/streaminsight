"""d_gw.py <source-id> [path...]: GET through probe-gateway from inside the cluster and print `GW <path> <status> <X-SI-Upstream> <bytes> <ms>`.
Default paths: thumbnail and pidstats?seconds=30. Used by G10 to see WHO answered (X-SI-Upstream: probe | legacy) and how fast."""
import http.client
import os
import sys
import time
import urllib.parse

G = os.environ.get("G_URL", "http://probe-gateway.streaminsight-staging.svc")
sid = urllib.parse.quote(sys.argv[1], safe="")
for path in sys.argv[2:] or ["thumbnail", "pidstats?seconds=30"]:
    host = urllib.parse.urlparse(G).netloc
    t0 = time.time()
    conn = http.client.HTTPConnection(host, timeout=20)
    conn.request("GET", f"/api/streams/{sid}/{path}")
    r = conn.getresponse()
    body = r.read()
    print("GW", path.split("?")[0], r.status, r.getheader("X-SI-Upstream"), len(body), int((time.time() - t0) * 1000))
