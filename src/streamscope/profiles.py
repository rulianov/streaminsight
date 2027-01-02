"""Channel profiles and "learn normal" (2.6.0, docs/design/product-implementation-plan.md 4.4, package 6C).

A profile is a set of values for input settings that exist since 2.1.0 (no new key in `streams[]`, no new column). Applying one
saves those values the way "Edit input" does, so they change which alarms the receiver raises. They never change Down, Degraded or
availability: those come from the fixed per-second rules of `service_state`. Which profile was applied is only a record, in the
`profile` entry of the channel settings:

    {"v":1,"id":"dvb|atsc|contribution|web|learned","applied_at":t,"values":{...},"learned":{"hours":24,"used_seconds":n}}

"Learn normal" reads stored 1-second samples, leaves out Down time and every second with a fault or without a measurement, and
proposes limits. It saves nothing. The page sends the values it showed back to the apply route, which saves exactly those.

GET  /api/channel-profiles                the four profiles and what each setting affects
GET  /api/channel-profiles/{id}           {"v","id","revision","record","current","differs","not_checked"}
POST /api/channel-profiles/{id}           {"revision", "profile", "values", "learned"?}: save `values`
GET  /api/learn-normal/{id}?hours=24      the proposal

The single application answers all four (`handle`). On Kubernetes source-registry answers `/api/channel-profiles` (it owns the
input settings) and metrics-service answers `/api/learn-normal` (it owns the samples), both with the functions below.
"""
from __future__ import annotations

import math
import time
from typing import Any
from urllib.parse import unquote

from . import service_state as ss
from .reporting import channel_history

PATH = "/api/channel-profiles"
LEARN_PATH = "/api/learn-normal"
VERSION = 1
LEARNED = "learned"

DEFAULT_HOURS, MAX_HOURS = 24, 168
MIN_USED_S = 3600          # fewer good seconds: no proposal
SHORT_S = 12 * 3600        # fewer good seconds: a proposal with a warning
MARGIN_S = 900.0           # read this far before the window, so a Down period that started earlier is known
# the columns of one sample, in the order `propose` reads them
COLUMNS = ("ts", "bitrate_bps", "df_ms", "pcr_oj_ms", "pcr_interval_max_ms", "ses_flags")

# key -> (kind, lowest, highest)
LIMITS: dict[str, tuple[str, float, float]] = {
    "psi_profile": ("choice", 0, 0),
    "pcr_repetition_limit_ms": ("float", 40, 100),
    "pcr_accuracy_alarm": ("bool", 0, 0),
    "pcr_jitter_limit_ms": ("float", 1, 10000),
    "df_limit_ms": ("float", 1, 10000),
    "expected_bitrate_bps": ("int", 0, 10**11),
    "bitrate_tolerance_percent": ("float", 1, 100),
}
UDP_ONLY = ("df_limit_ms", "pcr_jitter_limit_ms", "pcr_accuracy_alarm")     # measured from packet arrival: UDP and RTP only

FIELDS: dict[str, dict[str, str]] = {
    "psi_profile": {"label": "Service information", "unit": "", "alarm": "SDT_ERROR",
                    "effect": "dvb: a missing service description (SDT) raises an SDT error alarm. atsc: the SDT is optional."},
    "pcr_repetition_limit_ms": {"label": "Longest gap between clock references (PCR)", "unit": "ms", "alarm": "PCR_REPETITION_ERROR",
                                "effect": "100 is the TR 101 290 limit (P2 2.3a). With 40, gaps of 40 to 100 ms are also reported, as alarms outside TR 101 290."},
    "pcr_accuracy_alarm": {"label": "Clock accuracy alarm", "unit": "", "alarm": "PCR_ACCURACY",
                           "effect": "On: clock values that are off by more than 500 ns raise an alarm (constant-bitrate UDP/RTP only)."},
    "pcr_jitter_limit_ms": {"label": "Clock arrival jitter limit", "unit": "ms", "alarm": "PCR_JITTER",
                            "effect": "More jitter raises a PCR jitter alarm (UDP/RTP only)."},
    "df_limit_ms": {"label": "Burst limit (delay factor)", "unit": "ms", "alarm": "MDI_DELAY_FACTOR",
                    "effect": "Packets that arrive in larger bursts raise a delay factor alarm (UDP/RTP only)."},
    "expected_bitrate_bps": {"label": "Expected bitrate", "unit": "bit/s", "alarm": "BITRATE",
                             "effect": "Switches the bitrate alarm on (0: off). Also shown in reports."},
    "bitrate_tolerance_percent": {"label": "Allowed bitrate deviation", "unit": "%", "alarm": "BITRATE",
                                  "effect": "Used only when an expected bitrate is set."},
}
EFFECT = ("These limits decide which alarms are raised, and so what your notification rules can send. "
          "They do not change whether a channel is shown as Down or Degraded, and do not change availability figures. "
          "Saving a changed limit restarts the receiver of the channel: expect a short gap.")


def _profile(ident: str, name: str, description: str, psi: str, pcr: float, accuracy: bool, jitter: float, df: float,
             tolerance: float) -> dict[str, Any]:
    return {"id": ident, "name": name, "description": description, "values": {
        "psi_profile": psi, "pcr_repetition_limit_ms": pcr, "pcr_accuracy_alarm": accuracy, "pcr_jitter_limit_ms": jitter,
        "df_limit_ms": df, "bitrate_tolerance_percent": tolerance}}


PROFILES = (
    _profile("dvb", "European broadcast (DVB)", "DVB rules: service tables required, clock references every 40 ms.",
             "dvb", 40.0, True, 25.0, 50.0, 10.0),
    _profile("atsc", "US broadcast (ATSC)", "SDT optional, clock references every 100 ms.", "atsc", 100.0, True, 25.0, 50.0, 10.0),
    _profile("contribution", "Contribution over internet (SRT/RIST)",
             "Looser timing for a feed that crossed the internet. SRT and RIST inputs do not measure jitter or bursts.",
             "atsc", 100.0, False, 50.0, 100.0, 20.0),
    _profile("web", "Low-bandwidth web", "Variable bitrate and bursty delivery are normal.",
             "atsc", 100.0, False, 100.0, 200.0, 35.0),
)
IDS = (*(p["id"] for p in PROFILES), LEARNED)


# ---------------------------------------------------------------------------------------------------------- documents
def clean_values(values: Any) -> dict[str, Any]:
    """The values to save, type-checked; ValueError. Any subset of `LIMITS`, at least one."""
    if not isinstance(values, dict) or not values or set(values) - set(LIMITS):
        raise ValueError(f"values must be an object with any of: {', '.join(LIMITS)}")
    out: dict[str, Any] = {}
    for key, value in values.items():
        kind, low, high = LIMITS[key]
        if kind == "choice":
            ok = value in ("atsc", "dvb")
        elif kind == "bool":
            ok = type(value) is bool
        else:
            ok = type(value) in (int, float) and math.isfinite(value) and low <= value <= high
            if ok and kind == "int":
                ok = value == int(value) and (value == 0 or value >= 100_000)
            if ok and key == "pcr_repetition_limit_ms":
                ok = value in (40, 100)
        if not ok:
            raise ValueError(f"{key} has a value that is not allowed")
        out[key] = int(value) if kind == "int" else float(value) if kind == "float" else value
    return out


def clean(record: Any) -> dict[str, Any]:
    """A valid `profile` entry made of `record` (channel_settings.merge)."""
    if not isinstance(record, dict) or record.get("v", VERSION) != VERSION or record.get("id") not in IDS:
        raise ValueError("unsupported profile")
    at = record.get("applied_at")
    out = {"v": VERSION, "id": record["id"],
           "applied_at": float(at) if type(at) in (int, float) and math.isfinite(at) else None,
           "values": clean_values(record.get("values"))}
    learned = record.get("learned")
    if record["id"] == LEARNED and isinstance(learned, dict):
        out["learned"] = {key: learned[key] for key in ("hours", "used_seconds")
                          if type(learned.get(key)) is int and 0 <= learned[key] <= 10**7}
    return out


# ------------------------------------------------------------------------------------------------------- learn normal
def _percentile(ordered: list[float], share: float) -> float:
    return ordered[min(len(ordered) - 1, max(0, math.ceil(share * len(ordered)) - 1))]


def _stats(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    return {"median": round(_percentile(ordered, 0.5), 3), "p999": round(_percentile(ordered, 0.999), 3),
            "max": round(ordered[-1], 3)}


def _round_up(value: float, step: float) -> float:
    return float(math.ceil(value / step - 1e-9) * step)


def select(rows: list[Any], since: float) -> tuple[list[Any], dict[str, int]]:
    """The rows of the window that show normal operation, and how many were left out and why. `rows` (`COLUMNS`, time order)
    may start `MARGIN_S` before `since`."""
    counts = {"total": 0, "used": 0, "down": 0, "fault": 0, "not_measured": 0}
    if not rows:
        return [], counts
    pieces = list(ss.segments([(row[0], row[5]) for row in rows]))
    start, end = pieces[0][0], pieces[-1][1]
    down = [piece for period in ss.down_periods([p for p in pieces if p[2] is not None and p[2] & ss.SEVERE], start, end,
                                                [(a, b) for a, b, flags in pieces if flags is None])
            for piece in period["pieces"]]
    used, at = [], 0
    for row in rows:
        ts, flags = row[0], row[5]
        if ts <= since:
            continue
        counts["total"] += 1
        while at < len(down) and down[at][1] < ts - 1e-6:
            at += 1
        if at < len(down) and down[at][0] < ts - 1e-6:
            counts["down"] += 1
        elif flags is None:
            counts["not_measured"] += 1
        elif flags or not row[1] > 0:
            counts["fault"] += 1
        else:
            used.append(row)
    counts["used"] = len(used)
    return used, counts


def propose(channel: str, rows: list[Any], hours: int, since: float, until: float) -> dict[str, Any]:
    """The proposal of `GET /api/learn-normal/{id}`; `rows` as for `select`."""
    used, counts = select(rows, since)
    values: dict[str, Any] = {}
    evidence: dict[str, Any] = {}
    warnings: list[str] = []
    enough = len(used) >= MIN_USED_S
    if not enough:
        warnings.append(f"Not enough normal operation: {len(used) // 60} minutes of {MIN_USED_S // 60} needed. Nothing is proposed.")
    else:
        if len(used) < SHORT_S:
            warnings.append("Less than 12 hours of normal operation: busy and quiet times of the day may be missing.")
        if counts["down"]:
            warnings.append(f"The channel was Down for {max(1, counts['down'] // 60)} min in this time; that was left out.")
        if counts["fault"] + counts["not_measured"] > counts["total"] * 0.1:
            warnings.append("More than a tenth of the time had faults or no measurement and was left out. "
                            "Check that what is left is really normal.")
        rate = _stats([float(row[1]) for row in used])
        expected = int(round(rate["median"] / 10_000) * 10_000)
        deviation = sorted(abs(float(row[1]) - rate["median"]) / rate["median"] * 100 for row in used) if rate["median"] else []
        tolerance = max(5.0, _round_up(_percentile(deviation, 0.999) * 1.25, 1)) if deviation else 0.0
        evidence["expected_bitrate_bps"] = rate
        if expected >= 100_000 and 0 < tolerance <= 50:
            values["expected_bitrate_bps"] = expected
            values["bitrate_tolerance_percent"] = tolerance
        else:
            warnings.append("The bitrate is too low or varies too much for a fixed expectation; the bitrate alarm is not changed.")
        for key, column, floor, step, cap in (("df_limit_ms", 2, 50.0, 5, 1000.0), ("pcr_jitter_limit_ms", 3, 25.0, 5, 500.0)):
            seen = [float(row[column]) for row in used if row[column] is not None]
            if len(seen) < MIN_USED_S:
                continue                                      # not measured on this input (SRT, RIST)
            evidence[key] = stats = _stats(seen)
            values[key] = min(cap, max(floor, _round_up(stats["p999"] * 1.5, step)))
            if values[key] > 2 * floor:
                warnings.append(f"{FIELDS[key]['label']}: the proposed value is more than twice the usual one. "
                                "This may be a problem of the network rather than normal.")
        gaps = sorted(float(row[4]) for row in used if row[4] and row[4] > 0)
        if len(gaps) >= MIN_USED_S:
            evidence["pcr_repetition_limit_ms"] = _stats(gaps)
            usual = _percentile(gaps, 0.999)
            values["pcr_repetition_limit_ms"] = 40.0 if usual <= 40 else 100.0
            if usual > 100:
                warnings.append("Clock references are often more than 100 ms apart, which the standard does not allow.")
    return {"v": VERSION, "id": channel, "hours": hours, "since": since, "until": until, "enough": enough,
            "needed_seconds": MIN_USED_S, "samples": counts, "values": values, "evidence": evidence, "warnings": warnings}


# -------------------------------------------------------------------------------------------------------------- routes
def _channel(path: str, prefix: str) -> str | None:
    rest = path[len(prefix) + 1:]
    return unquote(rest) if path.startswith(prefix + "/") and rest and "/" not in rest else None


def serve_learn(handler: Any, samples: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """`samples(channel, since, until)` returns rows of `COLUMNS` in time order; it may raise UnknownChannel."""
    from . import channel_settings as cs

    channel = _channel(path, LEARN_PATH)
    if channel is None or method != "GET":
        return False
    try:
        raw = query.get("hours") or str(DEFAULT_HOURS)
        if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= MAX_HOURS:
            raise ValueError(f"hours must be a whole number from 1 to {MAX_HOURS}")
        if "\x00" in channel:
            raise ValueError("invalid input id")
        until = time.time()
        since = until - 3600.0 * int(raw)
        handler._json(propose(channel, samples(channel, since - MARGIN_S, until), int(raw), since, until))
    except cs.UnknownChannel:
        handler._json({"error": "unknown input"}, 404)
    except ValueError as exc:
        handler._json({"error": str(exc)}, 400)
    return True


def _current(config: dict[str, Any]) -> dict[str, Any]:
    from .monitor import StreamConfig

    defaults = StreamConfig.__dataclass_fields__
    return {key: config.get(key, defaults[key].default) for key in LIMITS}


def _state(channel: str, revision: int, settings: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    current, record = _current(config), settings.get("profile")
    values = record.get("values") if isinstance(record, dict) else None
    udp = str(config.get("url", "")).lower().startswith(("udp:", "rtp:"))
    return {"v": VERSION, "id": channel, "revision": revision, "record": record, "current": current,
            "differs": [k for k, v in (values or {}).items() if current.get(k) != v],
            "not_checked": [] if udp else list(UDP_ONLY)}


def _apply(store: Any, backend: Any, channel: str, body: Any) -> dict[str, Any]:
    from . import channel_settings as cs

    if not isinstance(body, dict) or type(body.get("revision")) is not int:
        raise ValueError("send revision, profile and values")
    record = clean({"id": body.get("profile"), "applied_at": time.time(), "values": body.get("values"),
                    "learned": body.get("learned")})
    config = backend.current(channel)
    revision, settings = store.get(channel)
    if revision != body["revision"]:
        raise cs.Conflict(revision, settings)
    changed = {k: v for k, v in record["values"].items() if _current(config)[k] != v}
    if changed:
        config = {**config, **backend.save(channel, changed)}        # as "Edit input": the receiver restarts
    for attempt in range(3):                       # the limits are saved; the record must not be lost to another save
        try:
            revision, settings = store.put(channel, revision, {"profile": record})
            break
        except cs.Conflict as exc:
            if attempt == 2:
                raise
            revision = exc.revision
    return {**_state(channel, revision, settings, config), "changed": sorted(changed)}


def _with_warning(backend: Any, channel: str, state: dict[str, Any]) -> dict[str, Any]:
    """``warning``: why the receiver does not run the saved values, when the backend knows (`backend.warning(id)`)."""
    text = getattr(backend, "warning", lambda _channel: None)(channel)
    return {**state, "warning": text} if text else state


def serve(handler: Any, store: Any, backend: Any, method: str, path: str) -> bool:
    """Answer `/api/channel-profiles` through `handler`. `store`: the channel-settings store; `backend.current(id)` is the input's
    settings and `backend.save(id, values)` saves some of them and returns the input as saved (both raise UnknownChannel)."""
    from . import channel_settings as cs

    if path == PATH and method == "GET":
        handler._json({"v": VERSION, "effect": EFFECT, "fields": FIELDS, "profiles": list(PROFILES)})
        return True
    channel = _channel(path, PATH)
    if channel is None or method not in ("GET", "POST"):
        return False
    try:
        if method == "GET":
            config = backend.current(channel)
            handler._json(_with_warning(backend, channel, _state(channel, *store.get(channel), config)))
        else:
            if int(handler.headers.get("Content-Length", "0")) > cs.MAX_BYTES:
                handler.close_connection = True
                raise ValueError("request body too large")
            body = handler._request_json()                  # read first: the connection stays usable after a refusal
            # a form on another web site cannot send this type without asking first
            if handler.headers.get_content_type() != "application/json":
                raise ValueError("send the values as application/json")
            handler._json(_with_warning(backend, channel, _apply(store, backend, channel, body)))
    except cs.UnknownChannel:
        handler._json({"error": "unknown input"}, 404)
    except cs.Conflict as exc:
        handler._json({"error": str(exc), "revision": exc.revision, "settings": exc.settings}, 409)
    except ValueError as exc:
        handler._json({"error": str(exc)}, 400)
    return True


class _Monitor:
    """The single application: inputs in config.json, samples in the `metrics` table."""

    def __init__(self, manager: Any) -> None:
        self.manager = manager

    def current(self, channel: str) -> dict[str, Any]:
        from . import channel_settings as cs

        for item in self.manager.settings.get("streams", []):
            if item.get("id") == channel:
                return dict(item)
        raise cs.UnknownChannel(channel)

    def save(self, channel: str, values: dict[str, Any]) -> dict[str, Any]:
        self.manager.save_stream({"id": channel, **values})
        return self.current(channel)

    def samples(self, channel: str, since: float, until: float) -> list[tuple]:
        self.current(channel)
        since = max(since, channel_history.removed(self.manager).get(channel, 0.0))   # not an earlier channel's samples
        with self.manager.store._reading() as db:
            return [tuple(row) for row in db.execute(
                f"SELECT {','.join(COLUMNS)} FROM metrics WHERE stream_id=? AND ts>? AND ts<=? ORDER BY ts",
                (channel, since, until)).fetchall()]


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    if not path.startswith((PATH, LEARN_PATH)):
        return False
    from . import channel_settings as cs

    monitor = _Monitor(handler.manager)
    if serve_learn(handler, monitor.samples, method, path, query):
        return True
    return serve(handler, cs.SqliteSettings(handler.manager), monitor, method, path)
