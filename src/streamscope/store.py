from __future__ import annotations

import contextlib
import json
import queue
import sqlite3
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Iterator

from . import alarm_search, history, link_loss, tr101290
from .psi import scte35_brief, scte35_direction
from .reporting import store as report_tables


# 2.7.0 incidents (docs/design/incidents-contract.md): the SQL both stores use. New tables only; an older version ignores them.
# `run(sql, args)` executes one statement with `?` placeholders and returns a cursor; the caller holds the transaction.
INCIDENT_KEEP_S = 90 * 86400                # closed incidents


def incident_schema(id_column: str, number: str) -> tuple[str, ...]:
    """`id_column`: a number that is never used twice (messages name it); `number`: the type of a time."""
    return (
        f"CREATE TABLE IF NOT EXISTS incidents (id {id_column}, v INTEGER NOT NULL, state TEXT NOT NULL, severity TEXT NOT NULL, "
        f"started {number} NOT NULL, opened {number} NOT NULL, updated {number} NOT NULL, closed {number}, revision INTEGER NOT NULL, "
        f"related TEXT NOT NULL, owner_name TEXT, owner_at {number})",
        "CREATE INDEX IF NOT EXISTS incidents_state ON incidents (state, started)",
        "CREATE TABLE IF NOT EXISTS incident_channels (incident_id BIGINT NOT NULL, channel_id TEXT NOT NULL, position INTEGER NOT NULL, "
        "data TEXT NOT NULL, PRIMARY KEY (incident_id, channel_id))",
        f"CREATE TABLE IF NOT EXISTS incident_notes (incident_id BIGINT NOT NULL, note_id INTEGER NOT NULL, at {number} NOT NULL, "
        "name TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY (incident_id, note_id))",
    )


def incident_load(run: Any, where: str, args: tuple = (), notes: bool = True) -> list[dict[str, Any]]:
    """The documents of `SELECT ... FROM incidents <where>`, with "notes" or only "note_count"."""
    out = []
    for r in run("SELECT v, id, state, started, opened, updated, closed, revision, severity, related, owner_name, owner_at "
                 f"FROM incidents {where}", args).fetchall():
        out.append({"v": r[0], "id": r[1], "state": r[2], "started": r[3], "opened": r[4], "updated": r[5], "closed": r[6],
                    "revision": r[7], "severity": r[8], "related": json.loads(r[9]),
                    "owner": None if r[10] is None else {"name": r[10], "at": r[11]}, "channels": []})
    if not out:
        return out
    by_id = {item["id"]: item for item in out}
    ids, marks = tuple(by_id), ",".join("?" * len(by_id))
    for r in run(f"SELECT incident_id, data FROM incident_channels WHERE incident_id IN ({marks}) ORDER BY incident_id, position",
                 ids).fetchall():
        by_id[r[0]]["channels"].append(json.loads(r[1]))
    for item in out:
        item.update({"notes": []} if notes else {"note_count": 0})
    if notes:
        for r in run(f"SELECT incident_id, note_id, at, name, body FROM incident_notes WHERE incident_id IN ({marks}) "
                     "ORDER BY incident_id, note_id", ids).fetchall():
            by_id[r[0]]["notes"].append({"id": r[1], "at": r[2], "name": r[3], "text": r[4]})
    else:
        for r in run(f"SELECT incident_id, COUNT(*) FROM incident_notes WHERE incident_id IN ({marks}) GROUP BY incident_id",
                     ids).fetchall():
            by_id[r[0]]["note_count"] = r[1]
    return out


def incident_list(run: Any, state: str, limit: int) -> list[dict[str, Any]]:
    """Open ones first, then by start, newest first. `state`: open, closed or all."""
    where, args = ("", ()) if state == "all" else ("WHERE state = ? ", (state,))
    return incident_load(run, f"{where}ORDER BY CASE state WHEN 'open' THEN 0 ELSE 1 END, started DESC, id DESC LIMIT ?",
                         (*args, int(limit)), notes=False)


def incident_save_step(run: Any, incident: dict[str, Any]) -> dict[str, Any]:
    """What the writer decided. A new incident (id None) is inserted; else everything but owner and notes is written."""
    fields = [incident[k] for k in ("state", "severity", "started", "opened", "updated", "closed")]
    related = json.dumps(incident["related"])
    if incident["id"] is None:
        row = run("INSERT INTO incidents (v, state, severity, started, opened, updated, closed, revision, related) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?) RETURNING id, revision", (incident["v"], *fields, related)).fetchall()
    else:
        row = run("UPDATE incidents SET state = ?, severity = ?, started = ?, opened = ?, updated = ?, closed = ?, related = ?, "
                  "revision = revision + 1 WHERE id = ? RETURNING id, revision", (*fields, related, incident["id"])).fetchall()
    if not row:                             # removed meanwhile
        return incident
    number, revision = row[0][0], row[0][1]
    run("DELETE FROM incident_channels WHERE incident_id = ?", (number,))
    for position, member in enumerate(incident["channels"]):
        run("INSERT INTO incident_channels (incident_id, channel_id, position, data) VALUES (?, ?, ?, ?)",
            (number, member["id"], position, json.dumps(member)))
    return {**incident, "id": number, "revision": revision}


def incident_change(run: Any, number: int, change: Any, lock: str = "") -> dict[str, Any] | None:
    """A user action: read, `change(document)`, write owner and new notes. `lock`: the row lock clause of the database."""
    if not run(f"SELECT id FROM incidents WHERE id = ?{lock}", (number,)).fetchall():
        return None
    before = incident_load(run, "WHERE id = ?", (number,))[0]
    after = change(before)
    owner = after["owner"] or {}
    revision = run("UPDATE incidents SET owner_name = ?, owner_at = ?, updated = ?, revision = revision + 1 WHERE id = ? "
                   "RETURNING revision", (owner.get("name"), owner.get("at"), after["updated"], number)).fetchall()[0][0]
    known = {note["id"] for note in before["notes"]}
    for note in after["notes"]:
        if note["id"] not in known:
            run("INSERT INTO incident_notes (incident_id, note_id, at, name, body) VALUES (?, ?, ?, ?, ?)",
                (number, note["id"], note["at"], note["name"], note["text"]))
    return {**after, "revision": revision}


def incident_prune(run: Any, now: float) -> int:
    old = "SELECT id FROM incidents WHERE state = 'closed' AND closed < ?"
    cutoff = (now - INCIDENT_KEEP_S,)
    for table in ("incident_channels", "incident_notes"):
        run(f"DELETE FROM {table} WHERE incident_id IN ({old})", cutoff)
    return run("DELETE FROM incidents WHERE state = 'closed' AND closed < ?", cutoff).rowcount


def _si_word(text: Any, word: str) -> bool:
    return tr101290.starts_word(None if text is None else str(text), word)


class Store:
    NETWORK_COLUMNS = (
        "iat_jitter_ms",
        "iat_max_ms",
        "df_ms",
        "mlr_pps",
        "loss_ts_packets",
        "pcr_oj_ms",
        "pcr_ac_ns",
        "pcr_drift_ppm",
        "rtp_jitter_ms",
        "receiver_lag_ms",
        "sample_interval_s",
        "socket_drops",
        "socket_drops_total",
        "telemetry_drops",
        "receiver_cpu_percent",
        "receiver_rss_bytes",
    )

    READERS = 4

    # Cycle 20 W1: shared media metadata. Added to `capture_meta` when missing (older databases), constant defaults only.
    MEDIA_META_COLUMNS = {
        "role": "TEXT NOT NULL DEFAULT ''",
        "tags": "TEXT NOT NULL DEFAULT '[]'",
        "settings": "TEXT NOT NULL DEFAULT '[]'",
        "raw": "TEXT NOT NULL DEFAULT '{}'",
        "origin": "TEXT NOT NULL DEFAULT '{}'",
        "sha256": "TEXT NOT NULL DEFAULT ''",
        "sha256_size": "INTEGER NOT NULL DEFAULT 0",
        "sha256_mtime": "REAL NOT NULL DEFAULT 0",
    }
    MEDIA_META_JSON = {"tags": [], "settings": [], "raw": {}, "origin": {}}
    MEDIA_META_FIELDS = ("title", "reference", "description", "source", *MEDIA_META_COLUMNS)

    def __init__(self, path: str | Path, retention_days: int = 30) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.retention_days = retention_days
        self.lock = threading.Lock()
        # Called with ("alarm" | "event", record) after each insert; must not block.
        self.listeners: list[Any] = []
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS metrics (
                ts REAL NOT NULL, stream_id TEXT NOT NULL, bitrate_bps REAL NOT NULL,
                packets INTEGER NOT NULL, cc_errors INTEGER NOT NULL, tei_errors INTEGER NOT NULL,
                sync_errors INTEGER NOT NULL, rtp_loss INTEGER NOT NULL, pcr_interval_max_ms REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS metrics_stream_ts ON metrics(stream_id, ts);
            CREATE TABLE IF NOT EXISTS alarms (
                id INTEGER PRIMARY KEY, ts REAL NOT NULL, stream_id TEXT NOT NULL,
                priority INTEGER NOT NULL, code TEXT NOT NULL, message TEXT NOT NULL,
                pid INTEGER, value REAL, acknowledged INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS alarms_stream_ts ON alarms(stream_id, ts);
            CREATE TABLE IF NOT EXISTS scte35 (
                id INTEGER PRIMARY KEY, ts REAL NOT NULL, stream_id TEXT NOT NULL,
                command TEXT NOT NULL, event_id INTEGER, pts_time INTEGER, data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS analyses (
                id INTEGER PRIMARY KEY, ts REAL NOT NULL, path TEXT NOT NULL, status TEXT NOT NULL,
                result TEXT, error TEXT
            );
            CREATE TABLE IF NOT EXISTS pid_metrics (
                ts REAL NOT NULL, stream_id TEXT NOT NULL, pid INTEGER NOT NULL, bitrate REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS pid_metrics_stream_ts ON pid_metrics(stream_id, ts);
            CREATE TABLE IF NOT EXISTS srt_metrics (
                ts REAL NOT NULL, stream_id TEXT NOT NULL, samples INTEGER NOT NULL,
                rtt_sum REAL NOT NULL, rtt_n INTEGER NOT NULL, rtt_min REAL, rtt_max REAL,
                buffer_sum REAL NOT NULL, latency_sum REAL NOT NULL, rate_sum REAL NOT NULL,
                packets_unique INTEGER NOT NULL, packets_lost INTEGER NOT NULL,
                packets_dropped INTEGER NOT NULL, packets_retransmitted INTEGER NOT NULL,
                packets_belated INTEGER NOT NULL, PRIMARY KEY(stream_id, ts)
            );
            CREATE TABLE IF NOT EXISTS host_metrics (
                ts REAL NOT NULL, cpu REAL, app_cpu REAL, memory REAL, app_memory REAL,
                swap REAL, load1 REAL
            );
            CREATE INDEX IF NOT EXISTS host_metrics_ts ON host_metrics(ts);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, ts REAL NOT NULL, severity TEXT NOT NULL,
                source TEXT NOT NULL, code TEXT NOT NULL, message TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
            CREATE TABLE IF NOT EXISTS capture_meta (
                path TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', reference TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
                created REAL NOT NULL, updated REAL NOT NULL
            );
        """)
        # Cycle 23 U5: the SCTE-35 list and its incremental refresh read by time, optionally per input or command, newest first with
        # id as the tie-break (the same order as scte35-service). Own statements, outside the schema script above.
        self.db.execute("CREATE INDEX IF NOT EXISTS scte35_ts ON scte35(ts DESC, id)")
        self.db.execute("CREATE INDEX IF NOT EXISTS scte35_stream_ts ON scte35(stream_id, ts DESC, id)")
        self.db.execute("CREATE INDEX IF NOT EXISTS scte35_command_ts ON scte35(command, ts DESC, id)")
        existing = {row[1] for row in self.db.execute("PRAGMA table_info(metrics)")}
        for column in self.NETWORK_COLUMNS:
            if column not in existing:
                self.db.execute(f"ALTER TABLE metrics ADD COLUMN {column} REAL")
        if "ses_flags" not in existing:  # 2.2.0: null = not measured; 2.1.0 names its columns, so it keeps working
            self.db.execute("ALTER TABLE metrics ADD COLUMN ses_flags INTEGER")
        for column, kind in zip(link_loss.COLUMNS, ("INTEGER", "INTEGER", "REAL")):  # 2.8.0, same rule as ses_flags
            if column not in existing:
                self.db.execute(f"ALTER TABLE metrics ADD COLUMN {column} {kind}")
        meta_columns = {row[1] for row in self.db.execute("PRAGMA table_info(capture_meta)")}
        for column, spec in self.MEDIA_META_COLUMNS.items():
            if column not in meta_columns:
                self.db.execute(f"ALTER TABLE capture_meta ADD COLUMN {column} {spec}")
        self.db.execute(
            "UPDATE analyses SET status='failed', error='Service restarted before analysis completed' WHERE status='running'"
        )
        for statement in incident_schema("INTEGER PRIMARY KEY AUTOINCREMENT", "REAL"):
            self.db.execute(statement)
        self.db.commit()
        # Cycle 22: report aggregates (rpt_* tables, streamscope/reporting/store.py); additive, 0.15.0 ignores them.
        report_tables.ensure_schema(self.db)
        self.last_metric: dict[str, float] = {}  # input id -> time of its last stored sample (idle samples, cycle 22)
        # Long reads (series, alarm lists, exports) run on separate read-only connections: in WAL mode they do not block the writer, so a
        # 10 s report never holds `self.lock`, which every receiver supervisor needs to store its metrics (cycle 19, telemetry loss).
        self.readers: queue.LifoQueue = queue.LifoQueue()
        self.reader_lock = threading.Lock()
        self.reader_count = 0

    def _open_reader(self) -> sqlite3.Connection | None:
        try:
            reader = sqlite3.connect(
                self.path.resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False
            )
            reader.row_factory = sqlite3.Row
            reader.execute("PRAGMA query_only=1")
            return reader
        except sqlite3.Error:
            return None

    @contextlib.contextmanager
    def _reading(self) -> Iterator[sqlite3.Connection]:
        """A read-only connection from a small pool (at most READERS); falls back to the writer under `self.lock` if none can be opened."""
        try:
            reader = self.readers.get_nowait()
        except queue.Empty:
            reader = None
            with self.reader_lock:
                if self.reader_count < self.READERS:
                    reader = self._open_reader()
                    if reader is not None:
                        self.reader_count += 1
            if reader is None and self.reader_count:
                reader = self.readers.get()
        if reader is None:
            with self.lock:
                yield self.db
            return
        try:
            yield reader
        finally:
            self.readers.put(reader)

    # ------------------------------------------------------------------ incidents (2.7.0)
    def _incidents(self, work: Any) -> Any:
        """`work(run)` in one transaction on the writer connection."""
        with self.lock, self.db:
            return work(self.db.execute)

    def open_incidents(self) -> list[dict[str, Any]]:
        return self._incidents(lambda run: incident_load(run, "WHERE state = 'open' ORDER BY started, id"))

    def save_step(self, incident: dict[str, Any]) -> dict[str, Any]:
        return self._incidents(lambda run: incident_save_step(run, incident))

    def step_incidents(self, step: Any) -> Any:
        """One look of the writer: `step(open incidents)` -> (incidents to save, pending), read and saved in one transaction.
        Returns pending."""
        def work(run: Any) -> Any:
            changed, pending = step(incident_load(run, "WHERE state = 'open' ORDER BY started, id"))
            for incident in changed:
                incident_save_step(run, incident)
            return pending

        return self._incidents(work)

    def get_incident(self, incident_id: int) -> dict[str, Any] | None:
        found = self._incidents(lambda run: incident_load(run, "WHERE id = ?", (incident_id,)))
        return found[0] if found else None

    def list_incidents(self, state: str, limit: int) -> list[dict[str, Any]]:
        return self._incidents(lambda run: incident_list(run, state, limit))

    def open_incident_count(self) -> int:
        return self._incidents(lambda run: run("SELECT COUNT(*) FROM incidents WHERE state = 'open'").fetchone()[0])

    def change_incident(self, incident_id: int, change: Any) -> dict[str, Any] | None:
        return self._incidents(lambda run: incident_change(run, incident_id, change))

    def prune_incidents(self, now: float | None = None) -> int:
        return self._incidents(lambda run: incident_prune(run, time.time() if now is None else now))

    def metric(self, stream_id: str, sample: dict[str, Any]) -> None:
        net = sample.get("network") or {}
        extra = [sample.get(c, net.get(c)) for c in self.NETWORK_COLUMNS]
        extra += link_loss.columns(sample.get("srt"))
        self.last_metric[stream_id] = float(sample.get("sampled_at") or time.time())
        with self.lock:
            self.db.execute(
                "INSERT INTO metrics(ts,stream_id,bitrate_bps,packets,cc_errors,tei_errors,sync_errors,rtp_loss,"
                f"pcr_interval_max_ms,ses_flags,{','.join(self.NETWORK_COLUMNS + link_loss.COLUMNS)}) VALUES({','.join('?' * (10 + len(extra)))})",
                (
                    sample.get("sampled_at", time.time()),
                    stream_id,
                    sample["bitrate_bps"],
                    sample["packets"],
                    sample["cc_errors"],
                    sample["tei_errors"],
                    sample["sync_errors"],
                    sample["rtp_loss"],
                    sample["pcr_interval_max_ms"],
                    sample.get("ses_flags"),
                    *extra,
                ),
            )
            self.db.commit()

        if sample.get("srt"):
            self.srt_metric(stream_id, sample["srt"])

    def tr101290_minute(self, stream_id: str, ts: float, counts: dict[str, Any]) -> None:
        """Exact TR 101 290 counter deltas of one minute, `{code: (priority, n)}` (cycle 22 G3), into `rpt_codes_15m`."""
        counts = {code: (int(v[0]), int(v[1])) for code, v in counts.items() if int(v[1]) > 0}
        if counts:
            with self.lock, self.db:
                report_tables.tr101290_minute(self.db, stream_id, ts, counts)

    def pid_metrics(self, stream_id: str, ts: float, rates: dict[int, float]) -> None:
        with self.lock:
            self.db.executemany(
                "INSERT INTO pid_metrics VALUES(?,?,?,?)",
                [(ts, stream_id, pid, rate) for pid, rate in rates.items()],
            )
            self.db.commit()

    def metric_series(
        self, stream_id: str, since: float, bucket: float, until: float | None = None
    ) -> list[dict[str, Any]]:
        with self._reading() as db:
            rows = db.execute(
                "SELECT CAST(ts/? AS INTEGER)*? AS t, AVG(bitrate_bps) AS bitrate_bps, MAX(iat_jitter_ms) AS iat_jitter_ms, "
                "MAX(iat_max_ms) AS iat_max_ms, MAX(df_ms) AS df_ms, MAX(mlr_pps) AS mlr_pps, "
                "SUM(loss_ts_packets) AS loss_ts_packets, MAX(pcr_oj_ms) AS pcr_oj_ms, MAX(pcr_ac_ns) AS pcr_ac_ns, "
                "AVG(pcr_drift_ppm) AS pcr_drift_ppm, MAX(rtp_jitter_ms) AS rtp_jitter_ms, "
                "MAX(receiver_lag_ms) AS receiver_lag_ms, MAX(sample_interval_s) AS sample_interval_s, "
                "SUM(socket_drops) AS socket_drops, MAX(socket_drops_total) AS socket_drops_total, "
                "MAX(telemetry_drops) AS telemetry_drops, "
                "MAX(receiver_cpu_percent) AS receiver_cpu_percent, MAX(receiver_rss_bytes) AS receiver_rss_bytes, "
                "MAX(pcr_interval_max_ms) AS pcr_interval_max_ms "
                "FROM metrics WHERE stream_id=? AND ts>=? AND ts<=? GROUP BY t ORDER BY t",
                (bucket, bucket, stream_id, since, until if until is not None else time.time()),
            ).fetchall()
        return [dict(row) for row in rows]

    def column_rows(self, stream_id: str, lo: float, hi: float, step: int, fields: list[str]) -> list[dict[str, Any]]:
        """Timeline columns (history.py): per epoch-aligned bucket of [lo, hi) the statistics of the given metrics columns."""
        columns = [f"{fn}({f}) AS \"{f}.{stat}\"" for f in fields if f in history.SERIES_FIELDS
                   for fn, stat in (("AVG", "avg"), ("MIN", "min"), ("MAX", "max"), ("SUM", "sum"))]
        with self._reading() as db:
            rows = db.execute(
                f"SELECT CAST(ts/? AS INTEGER)*? AS t, COUNT(*) AS n, {', '.join(columns)} "
                "FROM metrics WHERE stream_id=? AND ts>=? AND ts<? GROUP BY CAST(ts/? AS INTEGER) ORDER BY t",
                (step, step, stream_id, lo, hi, step),
            ).fetchall()
        return [dict(row) for row in rows]

    def pid_columns(self, stream_id: str, lo: float, hi: float, step: int, listed: list[int] | None) -> list[dict[str, Any]]:
        """Stored 1-minute PID averages per bucket: sum/min/max/count per PID and `total`, the minutes the bucket holds.
        PIDs outside `listed` (from PSI) are added together as PID -1, minute by minute."""
        key, values = "pid", []
        if listed:
            key, values = f"CASE WHEN pid IN ({','.join('?' * len(listed))}) THEN pid ELSE -1 END", list(listed)
        source = (f"(SELECT ts, {key} AS pid, SUM(bitrate) AS bitrate FROM pid_metrics "
                  "WHERE stream_id=? AND ts>=? AND ts<? GROUP BY ts, 2)")
        args = [*values, stream_id, lo, hi]
        with self._reading() as db:
            totals = dict(db.execute(f"SELECT CAST(ts/? AS INTEGER)*? AS t, COUNT(DISTINCT ts) FROM {source} GROUP BY 1",
                                     (step, step, *args)).fetchall())
            rows = db.execute(
                f"SELECT CAST(ts/? AS INTEGER)*? AS t, pid, SUM(bitrate) AS sum, MIN(bitrate) AS min, MAX(bitrate) AS max, "
                f"COUNT(*) AS count FROM {source} GROUP BY 1, pid ORDER BY 1, pid", (step, step, *args)).fetchall()
        return [{**dict(row), "total": totals[row["t"]]} for row in rows]

    ERROR_COUNTERS = ("cc_errors", "sync_errors")

    def error_windows(self, stream_ids: list[str], since: float) -> dict[str, dict[str, int]]:
        """Per input: continuity and sync errors counted since `since` from the stored 1 s totals (cycle 23 U3). The totals restart at 0 with
        the receiver, so a value lower than the one before is a reset and counts in full. Inputs without stored samples are left out."""
        result: dict[str, dict[str, int]] = {}
        with self._reading() as db:
            for stream_id in stream_ids:
                rows = db.execute(
                    "SELECT cc_errors, sync_errors FROM metrics WHERE stream_id=? AND ts>=? ORDER BY ts",
                    (stream_id, since),
                ).fetchall()
                if not rows:
                    continue
                totals = dict.fromkeys(self.ERROR_COUNTERS, 0)
                previous = rows[0]
                for row in rows[1:]:
                    for i, key in enumerate(self.ERROR_COUNTERS):
                        value, before = int(row[i] or 0), int(previous[i] or 0)
                        totals[key] += value - before if value >= before else value
                    previous = row
                result[stream_id] = totals
        return result

    def srt_metric(self, stream_id: str, point: dict[str, Any]) -> None:
        if not point.get("connected") or point.get("stale"):
            return
        rtt = point.get("rtt_ms")
        stamp = int(point["t"] // 60) * 60
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO srt_metrics VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(stream_id,ts) DO UPDATE SET samples=samples+1,"
                "rtt_sum=rtt_sum+excluded.rtt_sum,rtt_n=rtt_n+excluded.rtt_n,"
                "rtt_min=CASE WHEN rtt_min IS NULL THEN excluded.rtt_min WHEN excluded.rtt_min IS NULL THEN rtt_min ELSE MIN(rtt_min,excluded.rtt_min) END,"
                "rtt_max=CASE WHEN rtt_max IS NULL THEN excluded.rtt_max WHEN excluded.rtt_max IS NULL THEN rtt_max ELSE MAX(rtt_max,excluded.rtt_max) END,"
                "buffer_sum=buffer_sum+excluded.buffer_sum,latency_sum=latency_sum+excluded.latency_sum,rate_sum=rate_sum+excluded.rate_sum,"
                "packets_unique=packets_unique+excluded.packets_unique,packets_lost=packets_lost+excluded.packets_lost,"
                "packets_dropped=packets_dropped+excluded.packets_dropped,packets_retransmitted=packets_retransmitted+excluded.packets_retransmitted,"
                "packets_belated=packets_belated+excluded.packets_belated",
                (stamp, stream_id, 1, rtt or 0, int(rtt is not None), rtt, rtt,
                 point.get("buffer_ms") or 0, point.get("latency_ms") or 0, point.get("rate_mbps") or 0,
                 *(point.get(key, 0) for key in ("packetsUnique", "packetsLost", "packetsDropped", "packetsRetransmitted", "packetsBelated"))),
            )

    def srt_history(self, stream_id: str, since: float, until: float, bucket: int) -> list[dict[str, Any]]:
        bucket = max(60, bucket)
        with self._reading() as db:
            rows = db.execute(
                "SELECT CAST(ts/? AS INTEGER)*? AS t,SUM(samples) AS seconds,SUM(rtt_n) AS rtt_samples,"
                "SUM(rtt_sum)/NULLIF(SUM(rtt_n),0) AS rtt_ms,MIN(rtt_min) AS rtt_min_ms,MAX(rtt_max) AS rtt_max_ms,"
                "SUM(buffer_sum)/SUM(samples) AS buffer_ms,SUM(latency_sum)/SUM(samples) AS latency_ms,"
                "SUM(rate_sum)/SUM(samples) AS rate_mbps,SUM(packets_unique) AS packetsUnique,"
                "SUM(packets_lost) AS packetsLost,SUM(packets_dropped) AS packetsDropped,"
                "SUM(packets_retransmitted) AS packetsRetransmitted,SUM(packets_belated) AS packetsBelated "
                "FROM srt_metrics WHERE stream_id=? AND ts>=? AND ts<=? GROUP BY CAST(ts/? AS INTEGER) ORDER BY t",
                (bucket, bucket, stream_id, int(since // 60) * 60, until, bucket),
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------ link loss (2.8.0, link_loss.py)
    def link_errors(self, stream_id: str, since: float, until: float) -> list[float]:
        with self._reading() as db:
            return [row[0] for row in db.execute(
                "SELECT ts FROM metrics WHERE stream_id=? AND ts>=? AND ts<=? AND (loss_ts_packets>0 OR ses_flags & ?) ORDER BY ts",
                (stream_id, since, until, link_loss.ERROR_FLAGS))]

    def link_samples(self, stream_id: str, ranges: list[tuple[float, float]]) -> list[tuple]:
        """The samples (link_loss.ROW) of each range, in time order, each after the one sample before the range."""
        columns = ",".join(link_loss.ROW)
        out: list[tuple] = []
        with self._reading() as db:
            for lo, hi in ranges:
                out += map(tuple, db.execute(f"SELECT {columns} FROM metrics WHERE stream_id=? AND ts<? ORDER BY ts DESC LIMIT 1",
                                             (stream_id, lo)).fetchall())
                out += map(tuple, db.execute(f"SELECT {columns} FROM metrics WHERE stream_id=? AND ts>=? AND ts<=? ORDER BY ts",
                                             (stream_id, lo, hi)).fetchall())
        return out

    def link_buckets(self, stream_id: str, since: float, until: float, step: int) -> list[tuple]:
        with self._reading() as db:
            return [tuple(row) for row in db.execute(
                "SELECT CAST(ts/? AS INTEGER)*?, SUM(link_lost), SUM(link_dropped), MAX(link_rtt_ms) FROM metrics "
                "WHERE stream_id=? AND ts>=? AND ts<=? AND link_dropped IS NOT NULL GROUP BY CAST(ts/? AS INTEGER) ORDER BY 1",
                (step, step, stream_id, since, until, step))]

    def bitrate_series(self, stream_id: str, since: float, until: float, bucket: int) -> list[dict[str, Any]]:
        with self._reading() as db:
            rows = db.execute(
                "SELECT CAST(ts/? AS INTEGER)*? AS t, AVG(bitrate_bps) AS avg, MIN(bitrate_bps) AS min, "
                "MAX(bitrate_bps) AS max FROM metrics WHERE stream_id=? AND ts>=? AND ts<=? "
                "GROUP BY CAST(ts/? AS INTEGER) ORDER BY t",
                (bucket, bucket, stream_id, since, until, bucket),
            ).fetchall()
        return [dict(row) for row in rows]

    def pid_rows(self, stream_id: str, since: float, until: float | None = None,
                 bucket: int = 60) -> list[dict[str, Any]]:
        with self._reading() as db:
            rows = db.execute(
                "SELECT CAST(ts/? AS INTEGER)*? AS ts,pid,AVG(bitrate) AS bitrate "
                "FROM pid_metrics WHERE stream_id=? AND ts>=? AND ts<=? GROUP BY CAST(ts/? AS INTEGER),pid ORDER BY ts",
                (bucket, bucket, stream_id, since, until if until is not None else time.time(), bucket),
            ).fetchall()
        return [dict(row) for row in rows]

    def alarm(
        self,
        stream_id: str,
        priority: int,
        code: str,
        message: str,
        pid: int | None = None,
        value: float | int | None = None,
        timestamp: float | None = None,
    ) -> None:
        ts = timestamp if timestamp is not None else time.time()
        with self.lock:
            self.db.execute(
                "INSERT INTO alarms(ts,stream_id,priority,code,message,pid,value) VALUES(?,?,?,?,?,?,?)",
                (
                    ts,
                    stream_id,
                    priority,
                    code,
                    message,
                    pid,
                    value,
                ),
            )
            self.db.commit()
        self._notify("alarm", {"ts": ts, "stream_id": stream_id, "priority": priority, "code": code,
                               "message": message, "pid": pid, "value": value})

    def _notify(self, kind: str, record: dict[str, Any]) -> None:
        for listener in self.listeners:
            try:
                listener(kind, record)
            except Exception:
                pass

    def host_metric(self, sample: dict[str, Any]) -> None:
        with self.lock:
            self.db.execute(
                "INSERT INTO host_metrics(ts,cpu,app_cpu,memory,app_memory,swap,load1) VALUES(?,?,?,?,?,?,?)",
                tuple(
                    sample.get(k)
                    for k in (
                        "t",
                        "cpu",
                        "app_cpu",
                        "memory",
                        "app_memory",
                        "swap",
                        "load1",
                    )
                ),
            )
            self.db.commit()

    def host_series(self, since: float, bucket: float) -> list[dict[str, Any]]:
        with self._reading() as db:
            rows = db.execute(
                "SELECT MIN(ts) AS t, AVG(cpu) AS cpu, MAX(cpu) AS cpu_max, AVG(app_cpu) AS app_cpu, "
                "MAX(memory) AS memory, MAX(app_memory) AS app_memory, MAX(swap) AS swap, "
                "AVG(load1) AS load1 FROM host_metrics WHERE ts>=? "
                "GROUP BY CAST(ts/? AS INTEGER) ORDER BY t",
                (since, bucket),
            ).fetchall()
        return [dict(row) for row in rows]

    def last_host_sample(self) -> float | None:
        with self.lock:
            row = self.db.execute("SELECT MAX(ts) FROM host_metrics").fetchone()
        return row[0] if row else None

    def event(
        self,
        severity: str,
        source: str,
        code: str,
        message: str,
        timestamp: float | None = None,
    ) -> None:
        with self.lock:
            self.db.execute(
                "INSERT INTO events(ts,severity,source,code,message) VALUES(?,?,?,?,?)",
                (timestamp or time.time(), severity, source, code, message),
            )
            self.db.commit()
        self._notify("event", {"ts": timestamp or time.time(), "severity": severity, "source": source,
                               "code": code, "message": message})

    def last_event(self, codes: tuple[str, ...]) -> dict[str, Any] | None:
        with self.lock:
            row = self.db.execute(
                f"SELECT * FROM events WHERE code IN ({','.join('?' * len(codes))}) ORDER BY ts DESC LIMIT 1",
                codes,
            ).fetchone()
        return dict(row) if row else None

    HEALTH_ALARMS = {
        "RECEIVER_RESTART": "critical",
        "RECEIVER_DROPS": "critical",
        "INPUT_FAILED": "critical",
        "RECEIVER_BACKLOG": "warning",
        "SRT_DROPPED": "warning",
        "RIST_LOST": "warning",
        "INPUT_RECONNECT": "warning",
    }

    def health_events(self, since: float, limit: int = 500) -> list[dict[str, Any]]:
        """Host/service events merged with the input alarms that point at receiver health."""
        codes = tuple(self.HEALTH_ALARMS)
        with self._reading() as db:
            events = db.execute(
                "SELECT ts,severity,source,code,message FROM events WHERE ts>=? ORDER BY ts DESC LIMIT ?",
                (since, limit),
            ).fetchall()
            alarms = db.execute(
                f"SELECT ts,stream_id,code,message FROM alarms WHERE ts>=? AND code IN ({','.join('?' * len(codes))}) "
                "ORDER BY ts DESC LIMIT ?",
                (since, *codes, limit),
            ).fetchall()
        merged = [dict(row) for row in events] + [
            {
                "ts": row["ts"],
                "severity": self.HEALTH_ALARMS[row["code"]],
                "source": f"input {row['stream_id']}",
                "code": row["code"],
                "message": row["message"],
            }
            for row in alarms
        ]
        return sorted(merged, key=lambda item: item["ts"], reverse=True)[:limit]

    def scte35(self, stream_id: str, event: dict[str, Any]) -> None:
        summary = event.get("summary", {})
        with self.lock:
            self.db.execute(
                "INSERT INTO scte35(ts,stream_id,command,event_id,pts_time,data) VALUES(?,?,?,?,?,?)",
                (
                    event.get("timestamp", time.time()),
                    stream_id,
                    event.get("command", "unknown"),
                    summary.get("event_id"),
                    summary.get("pts_time"),
                    json.dumps(event),
                ),
            )
            self.db.commit()

    def create_analysis(self, path: str) -> int:
        with self.lock:
            cursor = self.db.execute(
                "INSERT INTO analyses(ts,path,status) VALUES(?,?,?)",
                (time.time(), path, "running"),
            )
            self.db.commit()
            return int(cursor.lastrowid)

    def finish_analysis(
        self, analysis_id: int, result: dict[str, Any] | None, error: str | None = None
    ) -> None:
        with self.lock:
            self.db.execute(
                "UPDATE analyses SET status=?,result=?,error=? WHERE id=?",
                (
                    "failed" if error else "complete",
                    json.dumps(result) if result else None,
                    error,
                    analysis_id,
                ),
            )
            self.db.commit()

    def clean_database(self, analysis_id: int | None = None) -> dict[str, Any]:
        with self.lock:
            if analysis_id is None:
                if self.db.execute(
                    "SELECT 1 FROM analyses WHERE status='running' LIMIT 1"
                ).fetchone():
                    raise ValueError(
                        "wait for running analyses to finish before clearing the database"
                    )
                tables = ("analyses", "alarms", "scte35", "metrics", "pid_metrics", "srt_metrics")
                with self.db:
                    deleted = {
                        table: self.db.execute(f"DELETE FROM {table}").rowcount
                        for table in tables
                    }
                    # cycle 22: report aggregates and runs go too (definitions, sets and windows stay); separate key
                    reports = {table: self.db.execute(f"DELETE FROM {table}").rowcount
                               for table in report_tables.CLEAN_TABLES}
            else:
                row = self.db.execute(
                    "SELECT status FROM analyses WHERE id=?", (analysis_id,)
                ).fetchone()
                if row is None:
                    raise ValueError("analysis record does not exist")
                if row["status"] == "running":
                    raise ValueError(
                        "wait for this analysis to finish before deleting it"
                    )
                with self.db:
                    deleted = {
                        "analyses": self.db.execute(
                            "DELETE FROM analyses WHERE id=?", (analysis_id,)
                        ).rowcount
                    }
            result: dict[str, Any] = {"deleted": deleted}
            if analysis_id is None:
                result["report_aggregates_deleted"] = reports
            try:
                self.db.execute("VACUUM")
                checkpoint = self.db.execute(
                    "PRAGMA wal_checkpoint(TRUNCATE)"
                ).fetchone()
                if checkpoint[0]:
                    result["warning"] = (
                        "records deleted; WAL truncation deferred because the database is busy"
                    )
            except sqlite3.Error as exc:
                result["warning"] = (
                    f"records deleted, but database compaction failed: {exc}"
                )
            return result

    def delete_stream_history(
        self, stream_id: str, batch: int = 5000
    ) -> dict[str, Any]:
        """Delete one input's stored rows in short batches: live receivers write metrics through the same lock."""
        deleted: dict[str, int] = {}
        for table in ("metrics", "pid_metrics", "alarms", "scte35", "srt_metrics", *report_tables.DATA_TABLES):
            total = 0
            while True:
                with self.lock, self.db:
                    count = self.db.execute(
                        f"DELETE FROM {table} WHERE rowid IN "
                        f"(SELECT rowid FROM {table} WHERE stream_id=? LIMIT ?)",
                        (stream_id, batch),
                    ).rowcount
                total += count
                if count < batch:
                    break
                time.sleep(0.005)
            deleted[table] = total
        reports = {t: deleted.pop(t) for t in report_tables.DATA_TABLES}  # cycle 22, own key (additive)
        return {"deleted": deleted, "report_aggregates_deleted": reports}

    def rows(
        self,
        table: str,
        stream_id: str | None = None,
        since: float | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        if table not in {"metrics", "alarms", "scte35", "analyses"}:
            raise ValueError("invalid table")
        clauses, values = [], []
        if stream_id and table != "analyses":
            clauses.append("stream_id=?")
            values.append(stream_id)
        if since:
            clauses.append("ts>=?")
            values.append(since)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        columns = "id,ts,path,status,error" if table == "analyses" else "*"
        with self._reading() as db:
            rows = db.execute(
                f"SELECT {columns} FROM {table}{where} ORDER BY ts DESC LIMIT ?",
                (*values, limit),
            ).fetchall()
        result = [dict(row) for row in rows]
        if table == "alarms":
            tr101290.annotate(result)
        if table == "metrics":  # ses_flags and the link counters are not part of this response: it keeps the 2.1.0 columns
            for item in result:
                for column in ("ses_flags", *link_loss.COLUMNS):
                    item.pop(column, None)
        if table == "scte35":
            for item in result:
                item["data"] = json.loads(item["data"])
        if table == "analyses":
            meta = self.capture_meta()
            for item in result:
                item["capture"] = meta.get(item["path"])
        return result

    # ------------------------------------------------------------ capture descriptions
    def set_capture_meta(
        self,
        path: str,
        title: str,
        reference: str,
        description: str,
        source: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self.lock:
            self.db.execute(
                "INSERT INTO capture_meta(path,title,reference,description,source,created,updated) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET title=excluded.title, "
                "reference=excluded.reference, description=excluded.description, updated=excluded.updated, "
                "source=CASE WHEN excluded.source='' THEN capture_meta.source ELSE excluded.source END",
                (path, title, reference, description, source or "", now, now),
            )
            self.db.commit()
        return self.capture_meta()[path]

    def capture_meta(self) -> dict[str, dict[str, Any]]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM capture_meta").fetchall()
        return {row["path"]: self._meta_row(row) for row in rows}

    # ------------------------------------------------------------ media metadata (cycle 20 W1)
    @classmethod
    def _meta_row(cls, row: sqlite3.Row) -> dict[str, Any]:
        """A capture_meta row with its JSON columns decoded (a damaged value reads as the empty default)."""
        item = dict(row)
        for key, default in cls.MEDIA_META_JSON.items():
            try:
                value = json.loads(item.get(key) or "null")
            except ValueError:
                value = None
            item[key] = value if isinstance(value, type(default)) else type(default)()
        return item

    def media_meta(self, path: str) -> dict[str, Any] | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM capture_meta WHERE path=?", (path,)).fetchone()
        return self._meta_row(row) if row else None

    def update_media_meta(self, path: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Partial upsert: only the given columns change (fields must be cleaned by the caller)."""
        unknown = set(fields) - set(self.MEDIA_META_FIELDS)
        if unknown:
            raise ValueError(f"unknown metadata field {sorted(unknown)[0]}")
        values = {
            key: json.dumps(value, separators=(",", ":")) if key in self.MEDIA_META_JSON else value
            for key, value in fields.items()
        }
        now = time.time()
        columns = ["path", *values, "created", "updated"]
        update = ", ".join([*(f"{key}=excluded.{key}" for key in values), "updated=excluded.updated"])
        with self.lock:
            self.db.execute(
                f"INSERT INTO capture_meta({','.join(columns)}) VALUES({','.join('?' * len(columns))}) "
                f"ON CONFLICT(path) DO UPDATE SET {update}",
                (path, *values.values(), now, now),
            )
            self.db.commit()
            row = self.db.execute("SELECT * FROM capture_meta WHERE path=?", (path,)).fetchone()
        return self._meta_row(row)

    def bulk_media_meta(
        self,
        paths: list[str],
        set_fields: dict[str, Any] | None = None,
        tags_add: list[str] | None = None,
        tags_remove: list[str] | None = None,
        max_tags: int = 16,
    ) -> int:
        """Same change on many files in one transaction; tags compare case-insensitively. Returns the number of paths."""
        set_fields = dict(set_fields or {})
        if set(set_fields) - {"role"}:
            raise ValueError("only role can be set in bulk")
        removed = {tag.casefold() for tag in tags_remove or []}
        now = time.time()
        with self.lock:
            for path in dict.fromkeys(paths):
                row = self.db.execute("SELECT tags FROM capture_meta WHERE path=?", (path,)).fetchone()
                try:
                    tags = json.loads(row["tags"]) if row else []
                except ValueError:
                    tags = []
                tags = [tag for tag in tags if isinstance(tag, str) and tag.casefold() not in removed]
                for tag in tags_add or []:
                    if tag.casefold() not in {t.casefold() for t in tags}:
                        tags.append(tag)
                if len(tags) > max_tags:
                    self.db.rollback()  # all or nothing
                    raise ValueError(f"at most {max_tags} tags")
                values = {**set_fields, "tags": json.dumps(tags, separators=(",", ":"))}
                columns = ["path", *values, "created", "updated"]
                update = ", ".join([*(f"{key}=excluded.{key}" for key in values), "updated=excluded.updated"])
                self.db.execute(
                    f"INSERT INTO capture_meta({','.join(columns)}) VALUES({','.join('?' * len(columns))}) "
                    f"ON CONFLICT(path) DO UPDATE SET {update}",
                    (path, *values.values(), now, now),
                )
            self.db.commit()
        return len(dict.fromkeys(paths))

    def delete_capture_meta(self, path: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM capture_meta WHERE path=?", (path,))
            self.db.commit()

    # ------------------------------------------------------------ SCTE-35 filtering
    @staticmethod
    def _scte_labels(event: dict[str, Any]) -> list[str]:
        return [
            f"{d.get('segmentation_type_hex', '')} {d.get('segmentation_type', '')}".strip()
            for d in event.get("descriptors") or []
            if d.get("tag") == 2
        ]

    SCTE_CANDIDATES = 50000          # post-filter scan limit (pid, flags, segmentation, CRC)

    def scte35_list(
        self, f: dict[str, Any], limit: int = 2000, fields: str | None = None, meta: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Newest first. `fields="summary"` returns psi.scte35_brief rows instead of the stored event (cycle 23 U5). `meta`, when given,
        receives `truncated: True` if the post filters scanned SCTE_CANDIDATES rows without filling `limit` (older matches unseen, U7)."""
        clauses, values = ["ts>=?", "ts<=?"], [
            f.get("since") or 0,
            f.get("until") or time.time() + 60,
        ]
        for column in ("stream_id", "command", "event_id"):
            if f.get(column) not in (None, ""):
                clauses.append(f"{column}=?")
                values.append(f[column])
        if f.get("q"):
            escaped = (
                str(f["q"])
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            clauses.append("data LIKE ? ESCAPE '\\'")
            values.append(f"%{escaped}%")
        post = any(
            f.get(k) not in (None, "")
            for k in ("pid", "immediate", "out_of_network", "segmentation")
        ) or f.get("crc_bad")
        with self._reading() as db:
            rows = db.execute(
                f"SELECT * FROM scte35 WHERE {' AND '.join(clauses)} ORDER BY ts DESC, id ASC LIMIT ?",
                (*values, self.SCTE_CANDIDATES if post else limit),
            ).fetchall()
        result = []
        for row in rows:
            event = json.loads(row["data"])
            detail = event.get("detail") or {}
            if f.get("pid") not in (None, "") and event.get("pid") != int(f["pid"]):
                continue
            if f.get("immediate") in ("1", "0") and bool(
                detail.get("splice_immediate")
            ) != (f["immediate"] == "1"):
                continue
            if f.get("out_of_network") in ("1", "0") and bool(
                scte35_direction(event)[0]
            ) != (f["out_of_network"] == "1"):
                continue
            if f.get("segmentation") and not any(
                str(f["segmentation"]).lower() in label.lower()
                for label in self._scte_labels(event)
            ):
                continue
            if f.get("crc_bad") and event.get("crc_ok") is not False:
                continue
            item = dict(row)
            item["data"] = event
            result.append(item)
            if len(result) >= limit:
                break
        if meta is not None:
            meta["truncated"] = bool(post and len(rows) >= self.SCTE_CANDIDATES and len(result) < limit)
        if fields == "summary":
            return [scte35_brief(item) for item in result]
        return result

    def scte35_event(self, event_id: int) -> dict[str, Any] | None:
        """One stored SCTE-35 row with the full decoded event (the Decode dialog of the summary list)."""
        with self._reading() as db:
            row = db.execute("SELECT * FROM scte35 WHERE id=?", (event_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["data"] = json.loads(item["data"])
        return item

    @staticmethod
    def _json_value(kind: str | None, value: Any) -> Any:
        """A value of SQLite json_type()/json_extract() as json.loads would have produced it."""
        if kind in ("true", "false"):
            return kind == "true"
        if kind in ("object", "array"):
            return json.loads(value)
        if kind in (None, "null"):
            return None
        return value

    def _scte_facet_events(self, db: sqlite3.Connection) -> Iterator[dict[str, Any]]:
        """Every stored event reduced to `pid` and `descriptors`, newest first (ts DESC, id ASC). JSON1 extracts the two keys in SQLite;
        a table with malformed or non-object JSON (or a SQLite without JSON1) takes the plain path, which raises where it always did."""
        try:
            rows = db.execute(
                "SELECT json_type(data), json_type(data,'$.pid'), json_extract(data,'$.pid'), json_type(data,'$.descriptors'), "
                "CASE WHEN json_type(data,'$.descriptors') IN ('object','array') THEN json_extract(data,'$.descriptors') END "
                "FROM scte35 ORDER BY ts DESC, id ASC"
            ).fetchall()
            exact = all(r[0] == "object" and (r[1] != "integer" or type(r[2]) is int) for r in rows)
        except sqlite3.OperationalError:
            rows, exact = [], False
        if exact:
            for _, pid_kind, pid, desc_kind, desc in rows:
                yield {"pid": self._json_value(pid_kind, pid), "descriptors": self._json_value(desc_kind, desc)}
            return
        for row in db.execute("SELECT data FROM scte35 ORDER BY ts DESC, id ASC"):
            yield json.loads(row[0])

    def scte35_facets(self) -> dict[str, Any]:
        """Counts per input, command, PID and segmentation type, all four over every stored event (cycle 23 U6; the PID and segmentation
        counts used to cover only the newest 5 000). Equal counts: inputs and commands by name descending, segmentation types in the order
        first seen newest first."""
        pids, labels = Counter(), Counter()
        with self._reading() as db:
            # Every row is read, so the answer is kept until the table changes (rows are only inserted and deleted, never updated).
            key = tuple(db.execute("SELECT count(*), max(id), min(id), max(ts) FROM scte35").fetchone())
            cached = getattr(self, "_scte_facets_cache", None)
            if cached and cached[0] == key:
                return json.loads(cached[1])
            streams = db.execute(
                "SELECT stream_id, COUNT(*) AS count FROM scte35 GROUP BY stream_id ORDER BY count DESC, stream_id DESC"
            ).fetchall()
            commands = db.execute(
                "SELECT command, COUNT(*) AS count FROM scte35 GROUP BY command ORDER BY count DESC, command DESC"
            ).fetchall()
            for event in self._scte_facet_events(db):
                if event.get("pid") is not None:
                    pids[event["pid"]] += 1
                labels.update(self._scte_labels(event))
        result = {
            "streams": [dict(r) for r in streams],
            "commands": [dict(r) for r in commands],
            "pids": [
                {"pid": pid, "count": count} for pid, count in sorted(pids.items())
            ],
            "segmentation_types": [
                {"label": label, "count": count}
                for label, count in labels.most_common()
            ],
        }
        self._scte_facets_cache = (key, json.dumps(result))
        return result

    def analysis(self, analysis_id: int) -> dict[str, Any] | None:
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM analyses WHERE id=?", (analysis_id,)
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["result"] = json.loads(item["result"]) if item["result"] else None
        item["capture"] = self.capture_meta().get(item["path"])
        return item

    @staticmethod
    def _alarm_where(f: dict[str, Any]) -> tuple[str, list[Any]]:
        clauses, values = ["ts>=?", "ts<=?"], [f["since"], f["until"]]
        for column in ("stream_id", "code", "priority", "pid"):
            if f.get(column) not in (None, ""):
                clauses.append(f"{column}=?")
                values.append(f[column])
        streams = list(f.get("stream_ids") or [])
        if streams:
            clauses.append(f"stream_id IN ({','.join('?' * len(streams))})")
            values.extend(streams)
        # A type selection is whole priority groups OR individual alarm codes.
        groups, codes = list(f.get("priorities") or []), list(f.get("codes") or [])
        if groups or codes:
            parts = []
            if groups:
                parts.append(f"priority IN ({','.join('?' * len(groups))})")
                values.extend(groups)
            if codes:
                parts.append(f"code IN ({','.join('?' * len(codes))})")
                values.extend(codes)
            clauses.append("(" + " OR ".join(parts) + ")")
        return " WHERE " + " AND ".join(clauses), values

    def alarm_list(self, f: dict[str, Any], limit: int = 2000) -> list[dict[str, Any]]:
        where, values = self._alarm_where(f)
        with self._reading() as db:
            rows = db.execute(
                f"SELECT * FROM alarms{where} ORDER BY ts DESC LIMIT ?",
                (*values, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def alarm_summary(self, f: dict[str, Any]) -> list[dict[str, Any]]:
        where, values = self._alarm_where(f)
        with self._reading() as db:
            rows = db.execute(
                "SELECT stream_id, code, pid, MIN(priority) AS priority, COUNT(*) AS count, MIN(ts) AS first_ts, MAX(ts) AS last_ts, "
                "(SELECT message FROM alarms b WHERE b.stream_id=a.stream_id AND b.code=a.code AND b.pid IS a.pid ORDER BY ts DESC LIMIT 1) AS last_message "
                f"FROM alarms a{where} GROUP BY stream_id, code, pid ORDER BY priority, count DESC",
                values,
            ).fetchall()
        return [dict(row) for row in rows]

    def alarm_timeline(self, f: dict[str, Any], bucket: float) -> list[dict[str, Any]]:
        where, values = self._alarm_where(f)
        with self._reading() as db:
            rows = db.execute(
                f"SELECT CAST((ts-?)/? AS INTEGER) AS b, stream_id, code, MIN(priority) AS priority, COUNT(*) AS count "
                f"FROM alarms{where} GROUP BY b, stream_id, code ORDER BY b",
                (f["since"], bucket, *values),
            ).fetchall()
        return [
            {
                "t": f["since"] + row["b"] * bucket,
                "stream_id": row["stream_id"],
                "code": row["code"],
                "priority": row["priority"],
                "count": row["count"],
            }
            for row in rows
        ]

    def alarm_spans(self, f: dict[str, Any]) -> list[dict[str, Any]]:
        """First and last event of every run of one input, type and PID (history.SPAN_SQL)."""
        since, until = history.spans_window(f["since"], f["until"])
        where, values = self._alarm_where({**f, "since": since, "until": until})
        with self._reading() as db:
            rows = db.execute(history.SPAN_SQL.format(where=where, gap=history.SPAN_GAP_S), values).fetchall()
        return [dict(row) for row in rows]

    def alarm_query(self, sql: str, params: list[Any]) -> list[tuple]:
        """One read for alarm_search: `?` placeholders, rows as tuples."""
        with self._reading() as db:
            db.create_function("si_word", 2, _si_word, deterministic=True)
            return [tuple(r) for r in db.execute(sql, params).fetchall()]

    @staticmethod
    def alarm_text_match(column: str, word: str) -> tuple[str, list[Any]]:
        """`word` at the start of a word of `column`; LIKE first, because it is fast."""
        return (f"({column} LIKE ? ESCAPE '\\' AND si_word({column}, ?))",
                ["%" + alarm_search.like_escape(word) + "%", word])

    def alarm_facets(self, since: float | None = None) -> dict[str, Any]:
        since = since or 0
        with self._reading() as db:
            codes = db.execute(
                "SELECT code, MIN(priority) AS priority, COUNT(*) AS count FROM alarms WHERE ts>=? "
                "GROUP BY code ORDER BY priority, code",
                (since,),
            ).fetchall()
            streams = db.execute(
                "SELECT stream_id, COUNT(*) AS count FROM alarms WHERE ts>=? GROUP BY stream_id "
                "ORDER BY stream_id",
                (since,),
            ).fetchall()
            pids = db.execute(
                "SELECT pid, COUNT(*) AS count FROM alarms WHERE ts>=? AND pid IS NOT NULL GROUP BY pid "
                "ORDER BY pid",
                (since,),
            ).fetchall()
            p1 = db.execute(
                "SELECT COUNT(*) FROM alarms WHERE priority=1 AND ts>=?",
                (time.time() - 3600,),
            ).fetchone()[0]
        return {
            "codes": tr101290.annotate([dict(r) for r in codes]),
            "streams": [dict(r) for r in streams],
            "pids": [dict(r) for r in pids],
            "p1_last_hour": p1,
        }

    # tables pruned by age; the per-input ones are deleted through their (stream_id, ts) index, input by input
    PRUNE_PER_STREAM = ("metrics", "pid_metrics", "alarms", "scte35", "srt_metrics")
    PRUNE_BY_TS = ("host_metrics", "events", "analyses")

    def prune_batched(self, stream_ids: list[str], now: float | None = None, batch: int = 5000,
                      pause: float = 0.005) -> dict[str, int]:
        """Hourly retention (cycle 22, finding F1): the same cutoff as `prune()`, in short `batch`-row transactions so
        receivers storing their samples through the same lock wait at most a few milliseconds."""
        cutoff = (now or time.time()) - self.retention_days * 86400
        deleted: dict[str, int] = {}
        jobs = [(table, "stream_id=? AND ts<?", (sid, cutoff)) for table in self.PRUNE_PER_STREAM for sid in stream_ids]
        jobs += [(table, "ts<?", (cutoff,)) for table in self.PRUNE_BY_TS]
        for table, where, args in jobs:
            while True:
                with self.lock, self.db:
                    count = self.db.execute(
                        f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {where} LIMIT ?)",
                        (*args, batch),
                    ).rowcount
                deleted[table] = deleted.get(table, 0) + count
                if count < batch:
                    break
                time.sleep(pause)
        return deleted

    def prune(self) -> None:
        cutoff = time.time() - self.retention_days * 86400
        with self.lock:
            for table in (
                "metrics",
                "alarms",
                "scte35",
                "analyses",
                "pid_metrics",
                "srt_metrics",
                "host_metrics",
                "events",
            ):
                self.db.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))
            self.db.commit()
