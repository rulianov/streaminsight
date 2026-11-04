"""POST /v1/admin/resync on the REAL service: how long until the anti-entropy round has run (last_antientropy_at advances)? Expectation: within ~RESYNC_POLL_S (5 s) + the round."""
import time
from lib7 import P, check, finish, jget
t0 = jget(P, "/v1/alarms/stats")[1]["last_antientropy_at"]
t_post = time.time()
s, r = jget(P, "/v1/admin/resync", "POST", {})
dt = None
while time.time() - t_post < 90:
    time.sleep(0.5)
    t1 = jget(P, "/v1/alarms/stats")[1]["last_antientropy_at"]
    if t1 and t1 > t0:
        dt = time.time() - t_post
        break
print(f"info: resync POST {s}; last_antientropy_at advanced after {dt if dt is None else round(dt, 1)} s (periodic round was due in {60 - (t_post - t0):.0f} s)")
check(dt is not None and dt <= 15 or (t_post - t0) > 40, "admin resync runs the anti-entropy round immediately (<= 15 s) unless the periodic round was about to run anyway", str(dt))
finish()
