from __future__ import annotations

from typing import Any

MAX_LOCATIONS = 25

# PCR limits shared with analyzer.TsAnalyzer (TR 101 290 2.3a/2.3b, ISO/IEC 13818-1 2.7.2).
PCR_DVB_INTERVAL_MS = 40.0          # TR 101 290 2.3a PCR_repetition_error (strict DVB; the default)
PCR_ISO_MAX_INTERVAL_MS = 100.0     # ISO/IEC 13818-1 maximum PCR interval (per-input option, e.g. ATSC feeds)
PCR_REPETITION_LIMITS_MS = (PCR_DVB_INTERVAL_MS, PCR_ISO_MAX_INTERVAL_MS)
PCR_DISCONTINUITY_MS = 100.0        # TR 101 290 2.3b: a PCR step outside 0..100 ms without discontinuity_indicator

# code -> (priority, parameter, unit, limit, explanation)
CHECKS: dict[str, tuple[int, str, str, float | None, str]] = {
    "PCR_INTERVAL_40MS": (3, "PCR repetition interval", "ms", PCR_DVB_INTERVAL_MS,
        "PCR interval is above 40 ms but within this input's 100 ms limit. TR 101 290 2.3a (DVB) and SCTE require a "
        "PCR at least every 40 ms; ISO/IEC 13818-1 (and ATSC) allow 100 ms. Longer gaps make receiver clock recovery "
        "(PLL) less stable, which shows up as jitter, audio drift or flicker on analogue outputs. Fix: lower the "
        "encoder/mux PCR period (20-35 ms)."),
    "PCR_REPETITION": (2, "PCR repetition interval", "ms", PCR_DVB_INTERVAL_MS,
        "PCR interval is above the input's PCR repetition limit: 40 ms by default (TR 101 290 2.3a "
        "PCR_repetition_error, strict DVB) or 100 ms when the input is set to the ISO/IEC 13818-1 maximum. Decoders "
        "can lose clock lock, causing freezes, audio clicks or resynchronisation. Typical causes: mux "
        "misconfiguration, PCR PID starvation or bursty IP delivery."),
    "PCR_DISCONTINUITY": (2, "PCR jump", "ms", PCR_DISCONTINUITY_MS,
        "PCR jumped (backwards or by more than 100 ms) without discontinuity_indicator (TR 101 290 2.3b). The decoder "
        "sees a clock error and must re-lock its STC: black or frozen frames and A/V glitches. At splice points the "
        "splicer must set discontinuity_indicator or keep PCR continuous."),
    "PCR_ACCURACY": (2, "PCR accuracy", "ns", 500,
        "PCR differs by more than ±500 ns from the value expected from its position in the stream at the TS rate "
        "(TR 101 290 2.4 PCR_accuracy_error). Caused by re-multiplexing without PCR restamping or by jitter added "
        "before PCR stamping. Receivers see it as clock jitter. Only valid for constant-bitrate TS."),
    "PTS_REPETITION": (2, "PTS repetition interval", "ms", 700,
        "No PTS on this video or audio PID for more than 700 ms (TR 101 290 2.5 PTS_error; subtitle, teletext and "
        "private-data PIDs are sporadic and not checked). The decoder has nothing to present on "
        "time: frozen video or muted audio. Caused by encoder stalls, missing packets or gaps in the source."),
    "TIMESTAMP_DISCONTINUITY": (3, "DTS jump", "ms", 1000,
        "Decode timestamp jumped backwards or forward by more than 1 s. Expected at splice points and source "
        "switches; elsewhere it indicates an encoder restart. Check that PCR jumps at the same place and that "
        "discontinuity_indicator is set, otherwise decoders glitch."),
    "TIMESTAMP_IRREGULAR": (3, "DTS step (frame cadence)", "ms", None,
        "Video decode-timestamp step differs from the nominal frame duration. Indicates dropped or repeated frames, "
        "variable frame rate or a mux timestamping error; visible as judder and can cause A/V drift."),
    "DTS_NOT_MONOTONIC": (2, "DTS order", "ms", 0,
        "DTS did not increase between consecutive access units. Decoding order is broken, so decoders may drop or "
        "repeat frames. Usually a mux or splice timestamping error."),
    "PTS_BEFORE_DTS": (2, "PTS − DTS", "ms", 0,
        "Presentation time is earlier than decode time, which is impossible per ISO/IEC 13818-1. The stream is "
        "mis-timestamped and decoders will drop the frame."),
    "BUFFER_UNDERFLOW": (1, "DTS − PCR (decoder buffer delay)", "ms", 0,
        "Access unit arrived after its decode time (DTS earlier than the current PCR). The decoder buffer "
        "underflows: frame drops, freezes or audio gaps. Caused by too little mux delay, late or bursty delivery, "
        "or video bitrate peaks above the mux rate."),
    "BUFFER_OVERFLOW_RISK": (2, "DTS − PCR (decoder buffer delay)", "ms", None,
        "Access unit arrives too long before its decode time. ISO/IEC 13818-1 limits buffer residence to 1 s for "
        "MPEG-2 video and audio and to 10 s for AVC/HEVC video. Beyond that, decoders overflow and discard data. "
        "Caused by excessive mux delay or a PCR/PTS offset error, often after re-stamping or splicing."),
    "BUFFER_DELAY_HIGH": (3, "DTS − PCR (decoder buffer delay)", "ms", 1000,
        "AVC/HEVC access unit arrives more than 1 s before its decode time. Allowed by ISO/IEC 13818-1 (up to 10 s), "
        "but many IRDs, transcoders and splicers size their buffers for 1 s, and it adds channel-change and splice "
        "latency. Check the encoder/mux VBV delay (initial_cpb_removal_delay) and mux delay settings."),
    "LOW_BUFFER_MARGIN": (3, "DTS − PCR (decoder buffer delay)", "ms", 10,
        "Access unit arrives less than 10 ms before its decode time. Any network jitter or bitrate peak will turn "
        "this into an underflow."),
    "EB_UNDERFLOW": (1, "Decoder buffer fullness at DTS", "bytes", 0,
        "At the access unit's decode time (DTS) not all of its bytes had arrived: bytes received up to that PCR time "
        "minus the bytes of earlier access units already removed was smaller than the access unit itself. A real "
        "decoder would have to wait, so you see a frozen or dropped frame or an audio gap. Caused by too little mux "
        "delay, bursty delivery, or a bitrate peak above the mux rate."),
}


class TimingDiagnostics:
    def __init__(self, limits: dict[str, float] | None = None) -> None:
        self.items: dict[tuple[str, int | None], dict[str, Any]] = {}
        self.limits = dict(limits or {})  # per-input limits that replace CHECKS' default in the report

    def record(self, code: str, pid: int | None, packet: int, stream_time: float | None, value: float,
               expected: float | None = None, higher_is_worse: bool = True) -> None:
        key = (code, pid)
        item = self.items.get(key)
        if item is None:
            item = self.items[key] = {"count": 0, "locations": [], "worst": None}
        item["count"] += 1
        location = {"packet": packet, "byte_offset": packet * 188,
                    "stream_time_s": None if stream_time is None else round(stream_time, 4), "value": round(value, 3)}
        if expected is not None:
            location["expected"] = round(expected, 3)
        if len(item["locations"]) < MAX_LOCATIONS:
            item["locations"].append(location)
        worst = item["worst"]
        if worst is None or (value > worst["value"] if higher_is_worse else value < worst["value"]):
            item["worst"] = location

    def report(self) -> list[dict[str, Any]]:
        rows = []
        for (code, pid), item in self.items.items():
            priority, parameter, unit, limit, explanation = CHECKS[code]
            limit = self.limits.get(code, limit)
            rows.append({"code": code, "priority": priority, "parameter": parameter, "pid": pid, "unit": unit,
                         "limit": limit, "count": item["count"], "worst": item["worst"],
                         "locations": item["locations"], "explanation": explanation})
        return sorted(rows, key=lambda r: (r["priority"], -r["count"]))
