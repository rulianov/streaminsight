#!/usr/bin/env bash
# G10 Retention and G11 Rollup on the scratch pipeline with rawRetentionHours=2 and retentionDays=1: fake old partitions are created, the partition role drops the expired ones, raw_floor advances, queries below it
# switch to the rollups (X-SI-Approximate: rollup-1m, values within rounding), rollup rows equal an aggregate of raw (1,000 random minutes), a dirty minute is recomputed.
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
SCR_RAW_H=2 SCR_DAYS=1 SCR_RATE=1 scr_up || { bad "scratch up"; finish; exit 1; }
ctl "rate?n=1" >/dev/null; sleep 200; scr_wait_caught 60 >/dev/null
ENV="MS_DB_SCHEMA=msscratch MS_RAW_RETENTION_HOURS=2 MS_RETENTION_DAYS=1"
role() { KS exec si9-drv -- env $ENV python -m metrics_service "$1" 2>&1 | tail -1; }
role rollup | sed 's/^/  /'
drv_checks d_rollup.py equal msscratch 1000
# fake old partitions: raw hours 3..6 h back and daily 2..3 d back (rows that nothing writes: pure drop test)
KS exec si9-drv -- env $ENV python - <<'PY'
import os, time
from metrics_service import schema as S
from metrics_service.store import PgStore
st = PgStore(os.environ["MS_DB_URL"], "msscratch")
now = time.time()
with st._conn() as c:
    for h in range(3, 7):
        c.execute(S.create_partition_sql("msscratch", S.RAW_TABLE, S.align(S.RAW_TABLE, now) - h * 3600))
    for d in (2, 3):
        c.execute(S.create_partition_sql("msscratch", S.MINUTE_TABLE, S.align(S.MINUTE_TABLE, now) - d * 86400))
print("fake partitions created")
PY
before=$(ssql "select count(*) from pg_inherits i join pg_class p on p.oid=i.inhparent where p.relname='samples_1s'" | jq -r '.[0][0]')
role partitions | sed 's/^/  /'
after=$(ssql "select count(*) from pg_inherits i join pg_class p on p.oid=i.inhparent where p.relname='samples_1s'" | jq -r '.[0][0]')
# the scratch writer's own maintenance may drop the fake partitions before the role runs (race): count the drops by the role OR the disappearance
[[ "$after" -lt "$before" ]] || grep -q '"dropped": "{.samples_1s.: [1-9]' <<<"$(role partitions)" && ok "expired raw partitions dropped ($before -> $after)" || bad "no partition dropped (or already dropped by the scratch writer before the role ran)"
old=$(ssql "select count(*) from pg_class where relname ~ '^samples_1s_p' and relname < '$(date -u -v-2H +samples_1s_p%Y%m%d%H 2>/dev/null || date -u -d '-2 hour' +samples_1s_p%Y%m%d%H)' and relkind='r'" | jq -r '.[0][0]'); [[ "$old" == 0 ]] && ok "no raw partition older than 2 h remains" || bad "$old old raw partitions remain"
floor=$(ssql "select value::text from meta where key='raw_floor'" | jq -r '.[0][0]'); echo "  raw_floor $floor"; python3 -c "import time,sys; sys.exit(0 if float('$floor') >= time.time()-3*3600 else 1)" && ok "raw_floor advanced to within 3 h of now" || bad "raw_floor $floor"
oldd=$(ssql "select count(*) from pg_class where relname ~ '^samples_1m_p' and relname < '$(date -u -v-1d +samples_1m_p%Y%m%d 2>/dev/null || date -u -d '-1 day' +samples_1m_p%Y%m%d)'" | jq -r '.[0][0]'); [[ "$oldd" == 0 ]] && ok "daily partitions older than the retention dropped" || bad "$oldd old daily partitions"
# the rollup tier: remove raw rows below an aligned floor (the scratch has fewer than 2 h of data) and publish it
KS exec si9-drv -- env $ENV python - <<'PY'
import os, time
from metrics_service.store import PgStore
st = PgStore(os.environ["MS_DB_URL"], "msscratch")
floor_ = float(int(time.time() - 120) // 60 * 60)
with st._conn() as c:
    c.execute("delete from samples_1s where ts < %s", (floor_,))
st.set_meta("raw_floor", floor_)
print("raw_floor", floor_)
PY
sleep 12
drv_checks d_rollup.py tier msscratch si9s-api:80 c9-s00
drv_checks d_rollup.py dirty msscratch
finish
