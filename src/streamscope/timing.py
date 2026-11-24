from __future__ import annotations

from typing import Any, Callable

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

    "PES_HEADER_ERROR": (2, "PES header", "count", 0,
        "A PES header is malformed: PTS_DTS_flags is '01' (forbidden), PES_header_data_length is too short for the "
        "timestamps announced by the flags, a timestamp prefix is wrong (0010 for PTS only, 0011 then 0001 for PTS and "
        "DTS) or a marker bit of a PTS/DTS field is 0 (ISO/IEC 13818-1 2.4.3.7). The timestamp is not used. Decoders "
        "may ignore the PES, mis-time it or lose sync. Usually a muxer or re-stamper bug."),
    "DTS_MISSING": (2, "DTS missing (DTS = PTS implied)", "ms", 0,
        "The DTS steps back or stays equal where one of the two video PES has only a PTS (PTS_DTS_flags='10', so the "
        "DTS is taken equal to the PTS). Pictures that are decoded before they are presented (I/P pictures of a stream "
        "with B pictures) need an explicit DTS. Decoders then schedule them at the wrong time: freezes, dropped "
        "frames or A/V desynchronisation. Fix: make the encoder or mux write PTS and DTS on every reordered picture."),
    "PTS_PCR_TIMEBASE": (1, "DTS - PCR (time base)", "ms", 10000,
        "DTS differs from the PCR by more than 10 s, so the timestamps and the PCR are not on the same clock (or a "
        "splice moved one of them). Typical causes: PCR carried on the wrong PID, PCR re-stamped without re-stamping "
        "PTS/DTS, or a splice without a PCR discontinuity. The decoder cannot schedule the stream: nothing is "
        "presented, or the buffer overflows or underflows."),
    "PCR_MISSING": (2, "PTS span without PCR", "ms", 500,
        "The program's PCR_PID carries no PCR at all although video or audio PIDs carry PTS over at least 0.5 s. No "
        "system time clock can be rebuilt, so decoders cannot lock and every STC column of the PES timing table is "
        "empty. Check the PCR_PID field of the PMT and the mux PCR settings."),
    "PTS_DUPLICATE": (2, "Equal PTS on consecutive pictures", "count", 0,
        "Two consecutive video PES that both start a picture carry the same PTS: two pictures with one presentation "
        "time. The decoder drops or replaces one of them (a visible skip or a glitch)."),
    "PTS_WITHOUT_AU": (3, "PTS on a PES without a picture start", "count", 0,
        "A video PES carries a PTS although no picture starts in it (for example slices of one picture split over "
        "several PES that all repeat the PTS). ISO/IEC 13818-1 ties the PTS to the first access unit that starts in "
        "the PES. Most decoders tolerate it; splicers and re-muxers may count frames wrongly."),
    "PES_NO_PTS": (3, "Picture start without PTS", "count", 0,
        "A video access unit starts in a PES that has no PTS. ISO/IEC 13818-1 allows it (the decoder interpolates), "
        "but broadcast profiles such as ATSC A/53 expect a PTS in every picture's PES header. Retiming, splicing and "
        "PES-level tools cannot place such a picture."),
    "MULTIPLE_AU_PER_PES": (3, "Pictures per PES", "pictures", 1,
        "More than one video frame starts in a single PES. ATSC A/53 allows at most one coded frame per PES. The PTS "
        "only describes the first one, so the others are timed by interpolation, which is fragile at splices."),
    "AUDIO_PTS_GAP": (2, "Audio PTS step minus the audio duration", "ms", 0,
        "The next audio PES starts later than the end of the previous one (a gap of at least half a frame, under 1 s). "
        "The decoder inserts silence or mutes: audible dropouts. Causes: lost audio, an encoder restart or "
        "re-stamping on arrival time."),
    "AUDIO_PTS_OVERLAP": (2, "Audio PTS step minus the audio duration", "ms", 0,
        "The next audio PES starts earlier than the end of the previous one (an overlap of at least half a frame, "
        "this includes equal PTS). The decoder drops samples: audible clicks or repeated audio."),
    "AUDIO_PTS_JITTER": (3, "Audio PTS step minus the audio duration", "ms", 0,
        "Audio PTS deviates from the position given by the sample count by more than 2 ticks (22 us) but less than "
        "half a frame. Typical cause: audio stamped on arrival instead of from the sample count. Can accumulate into "
        "drift in decoders that follow the PTS."),
    "TIMESTAMP_STC_DRIFT": (2, "Audio PTS drift against the STC", "ppm", 10,
        "Audio PTS (PTS minus STC) drifts steadily against the PCR clock: the audio and the PCR are not locked "
        "(different clocks in the encoder). Over hours the audio goes out of sync with the video or the buffers "
        "overflow or underflow. Measured over at least 60 s inside one PCR segment."),
    "FRAME_RATE_MISMATCH": (3, "Common DTS step", "ms", None,
        "None of the frequent video DTS steps matches the frame period, the field period or the 3:2 pulldown cadence "
        "that the stream declares (VUI timing or sequence header). The timestamps run at another rate than the "
        "bitstream announces: wrong frame-rate metadata or a re-timed stream."),
    "REORDER_DEPTH": (3, "Largest PTS - DTS (frames)", "frames", None,
        "The largest PTS - DTS exceeds the picture reordering the stream declares (max_num_reorder_frames, "
        "sps_max_num_reorder_pics, or one B-picture delay for MPEG-2). Either the declaration is wrong or the "
        "stream is stamped with extra latency."),
}

# Codes that belong to one PES row of the PES timing table (everything except stream-level PCR codes).
PES_ROW_CODES = frozenset({
    "PTS_REPETITION", "TIMESTAMP_DISCONTINUITY", "TIMESTAMP_IRREGULAR", "DTS_NOT_MONOTONIC", "PTS_BEFORE_DTS",
    "BUFFER_UNDERFLOW", "BUFFER_OVERFLOW_RISK", "BUFFER_DELAY_HIGH", "LOW_BUFFER_MARGIN", "EB_UNDERFLOW",
    "PES_HEADER_ERROR", "DTS_MISSING", "PTS_PCR_TIMEBASE", "PTS_DUPLICATE", "PTS_WITHOUT_AU", "PES_NO_PTS",
    "MULTIPLE_AU_PER_PES", "AUDIO_PTS_GAP", "AUDIO_PTS_OVERLAP", "AUDIO_PTS_JITTER", "TIMESTAMP_STC_DRIFT",
    "FRAME_RATE_MISMATCH", "REORDER_DEPTH"})

# Thresholds of the new PES checks.
DTS_TIMEBASE_LIMIT_S = 10.0
AUDIO_JITTER_MIN_TICKS = 2.0        # 90 kHz ticks
DRIFT_MIN_SPAN_S = 60.0
DRIFT_LIMIT_PPM = 10.0
PCR_MISSING_MIN_SPAN_S = 0.5


class TimingDiagnostics:
    def __init__(self, limits: dict[str, float] | None = None) -> None:
        self.items: dict[tuple[str, int | None], dict[str, Any]] = {}
        self.limits = dict(limits or {})  # per-input limits that replace CHECKS' default in the report
        self.on_record: Callable[[str, int | None, int], None] | None = None  # (code, pid, packet) of every occurrence

    def record(self, code: str, pid: int | None, packet: int, stream_time: float | None, value: float,
               expected: float | None = None, higher_is_worse: bool = True) -> None:
        if self.on_record is not None:
            self.on_record(code, pid, packet)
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
