import sys
sys.path.insert(0, "/work")
from lib12 import *
s, j, ms = jget("http://alarm-service-api.streaminsight-staging.svc", "/v1/alarms/stats")
print("alarm-service stats:", s, json.dumps(j)[:600] if j else None)
s, j, ms = jget("http://scte35-service-api.streaminsight-staging.svc", "/v1/scte35/stats")
print("scte35 stats:", s, json.dumps(j)[:400] if j else None)
