"""Tables, columns and partition helpers (design docs/design/cycle9-metrics-service.md section 2). Pure; the SQL runs in store.py.

Types reproduce SQLite affinity on output: REAL -> float8 (an integer value comes back as 0.0), INTEGER -> int8.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

SCHEMA_VERSION = 1             # step 1; step 2 (cycle 22 report tables) is reports.SCHEMA_SQL, applied by PgStore.migrate after this one

NETWORK_COLUMNS = ("iat_jitter_ms", "iat_max_ms", "df_ms", "mlr_pps", "loss_ts_packets", "pcr_oj_ms", "pcr_ac_ns", "pcr_drift_ppm",
                   "rtp_jitter_ms", "receiver_lag_ms", "sample_interval_s", "socket_drops", "socket_drops_total", "telemetry_drops",
                   "receiver_cpu_percent", "receiver_rss_bytes")                       # Store.NETWORK_COLUMNS
FIXED_REAL = ("bitrate_bps", "pcr_interval_max_ms")
FIXED_INT = ("packets", "cc_errors", "tei_errors", "sync_errors", "rtp_loss")
# `SELECT *` order of the legacy metrics table, without stream_id (it is the source). ts first.
ROW_COLUMNS = ("bitrate_bps", "packets", "cc_errors", "tei_errors", "sync_errors", "rtp_loss", "pcr_interval_max_ms") + NETWORK_COLUMNS
LEGACY_KEYS = ("ts", "stream_id") + ROW_COLUMNS                                         # keys of GET /api/metrics rows, in order
REQUIRED = FIXED_REAL + FIXED_INT                                                      # NOT NULL in legacy

# metric_series (store.py:138-147): which aggregate each column gets, in output order
SERIES_COLUMNS = (
    ("bitrate_bps", "avg"), ("iat_jitter_ms", "max"), ("iat_max_ms", "max"), ("df_ms", "max"), ("mlr_pps", "max"),
    ("loss_ts_packets", "sum"), ("pcr_oj_ms", "max"), ("pcr_ac_ns", "max"), ("pcr_drift_ppm", "avg"), ("rtp_jitter_ms", "max"),
    ("receiver_lag_ms", "max"), ("sample_interval_s", "max"), ("socket_drops", "sum"), ("socket_drops_total", "max"),
    ("telemetry_drops", "max"), ("receiver_cpu_percent", "max"), ("receiver_rss_bytes", "max"), ("pcr_interval_max_ms", "max"),
)
MAX_COLUMNS = tuple(c for c, f in SERIES_COLUMNS if f == "max")
SUM_COLUMNS = tuple(c for c, f in SERIES_COLUMNS if f == "sum")
SRT_COLUMNS = ("samples", "rtt_sum", "rtt_n", "rtt_min", "rtt_max", "buffer_sum", "latency_sum", "rate_sum", "packets_unique",
               "packets_lost", "packets_dropped", "packets_retransmitted", "packets_belated")      # srt_metrics after (ts, stream_id)
SRT_INT = ("samples", "rtt_n", "packets_unique", "packets_lost", "packets_dropped", "packets_retransmitted", "packets_belated")
RAW_TABLE, MINUTE_TABLE, PID_TABLE, SRT_TABLE = "samples_1s", "samples_1m", "pid_1m", "srt_1m"
HOUR, DAY = 3600, 86400


def _raw_columns() -> str:
    cols = ["source_key int NOT NULL", "ts float8 NOT NULL", "origin smallint NOT NULL"]
    cols += [f"{c} float8 NOT NULL" for c in FIXED_REAL[:1]] + [f"{c} int8 NOT NULL" for c in FIXED_INT] + ["pcr_interval_max_ms float8 NOT NULL"]
    cols += [f"{c} float8" for c in NETWORK_COLUMNS]
    return ",\n  ".join(cols)


def _minute_columns() -> str:
    cols = ["source_key int NOT NULL", "minute float8 NOT NULL", "n int NOT NULL", "bitrate_sum float8 NOT NULL", "bitrate_min float8 NOT NULL",
            "bitrate_max float8 NOT NULL", "pcr_drift_sum float8", "pcr_drift_n int NOT NULL"]
    cols += [f"max_{c} float8" for c in MAX_COLUMNS] + [f"sum_{c} float8" for c in SUM_COLUMNS]
    return ",\n  ".join(cols)


SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS sources (
  source_key int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  source_id text COLLATE "C" NOT NULL UNIQUE,
  first_seen float8 NOT NULL,
  record_origin smallint,
  record_ts float8,
  last_boot text
);
CREATE TABLE IF NOT EXISTS {RAW_TABLE} (
  {_raw_columns()},
  PRIMARY KEY (source_key, ts)
) PARTITION BY RANGE (ts);
CREATE TABLE IF NOT EXISTS {MINUTE_TABLE} (
  {_minute_columns()},
  PRIMARY KEY (source_key, minute)
) PARTITION BY RANGE (minute);
CREATE TABLE IF NOT EXISTS {PID_TABLE} (
  source_key int NOT NULL, ts float8 NOT NULL, pid int NOT NULL, bitrate float8 NOT NULL, origin smallint NOT NULL,
  PRIMARY KEY (source_key, ts, pid)
) PARTITION BY RANGE (ts);
CREATE TABLE IF NOT EXISTS {SRT_TABLE} (
  source_key int NOT NULL, ts float8 NOT NULL, samples int8 NOT NULL, rtt_sum float8 NOT NULL, rtt_n int8 NOT NULL, rtt_min float8, rtt_max float8,
  buffer_sum float8 NOT NULL, latency_sum float8 NOT NULL, rate_sum float8 NOT NULL, packets_unique int8 NOT NULL, packets_lost int8 NOT NULL,
  packets_dropped int8 NOT NULL, packets_retransmitted int8 NOT NULL, packets_belated int8 NOT NULL, origin smallint NOT NULL, last_t float8,
  PRIMARY KEY (source_key, ts)
) PARTITION BY RANGE (ts);
CREATE TABLE IF NOT EXISTS ingest_state (name text PRIMARY KEY, last_seq bigint NOT NULL, updated timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS meta (key text PRIMARY KEY, value jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS rollup_dirty (source_key int NOT NULL, minute float8 NOT NULL, PRIMARY KEY (source_key, minute));
CREATE TABLE IF NOT EXISTS dead_letter (id bigserial PRIMARY KEY, seq bigint NOT NULL, op text, source_id text, error text NOT NULL, attempts int NOT NULL,
  payload jsonb, parked_at timestamptz NOT NULL DEFAULT now());
INSERT INTO schema_version VALUES ({SCHEMA_VERSION}) ON CONFLICT DO NOTHING;
INSERT INTO ingest_state (name, last_seq) VALUES ('TELEMETRY', 0) ON CONFLICT DO NOTHING;
"""

# parent table -> (partition step in seconds, "raw" retention is hours, the others days)
PARTITIONED = {RAW_TABLE: HOUR, MINUTE_TABLE: DAY, PID_TABLE: DAY, SRT_TABLE: DAY}


def part_name(table: str, start: int) -> str:
    """samples_1s_p2026110612 (hourly) / samples_1m_p20261106 (daily), UTC."""
    t = datetime.fromtimestamp(start, tz=timezone.utc)
    return f"{table}_p{t:%Y%m%d%H}" if PARTITIONED[table] == HOUR else f"{table}_p{t:%Y%m%d}"


def part_start(table: str, name: str) -> int | None:
    """Inverse of part_name for a partition of `table`, None for a foreign name."""
    prefix = f"{table}_p"
    if not name.startswith(prefix):
        return None
    tail = name[len(prefix):]
    try:
        if PARTITIONED[table] == HOUR and len(tail) == 10:
            return int(datetime.strptime(tail, "%Y%m%d%H").replace(tzinfo=timezone.utc).timestamp())
        if PARTITIONED[table] == DAY and len(tail) == 8:
            return int(datetime.strptime(tail, "%Y%m%d").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return None
    return None


def align(table: str, ts: float) -> int:
    step = PARTITIONED[table]
    return int(ts // step) * step


def create_partition_sql(schema: str, table: str, start: int) -> str:
    step = PARTITIONED[table]
    return (f'CREATE TABLE IF NOT EXISTS "{schema}"."{part_name(table, start)}" PARTITION OF "{schema}"."{table}" '
            f"FOR VALUES FROM ({start}) TO ({start + step})")


def now() -> float:
    return time.time()
