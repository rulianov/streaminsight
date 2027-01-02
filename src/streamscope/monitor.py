from __future__ import annotations

import fcntl
import hashlib
import json
import os
import queue
import re
import select
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from collections import deque
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .analyzer import (DEFAULT_PSI_PROFILE, PID_TIMEOUT_S, PSI_PROFILES, SrtDeframer, TsAnalyzer, strip_rtp)
from .timing import PCR_DVB_INTERVAL_MS, PCR_REPETITION_LIMITS_MS
from . import cachectl
from .media import _showinfo
from .tsdetect import NOT_TS_MESSAGE as NON_TS_ANALYZE_MESSAGE, is_mpegts
from .health import HealthSampler, StorageScanner, storage_spec
from .notify import Notifier
from .psi import SPLICE_COMMANDS
from . import capturegroup, channel_settings, channel_status, content_check, history, service_info, tr101290
from .receiver import ProcessWorker
from .riststats import RIST_DEFAULT_BUFFER_MS, RistStats, parse_line as parse_rist_line
from .service_state import NO_SIGNAL, ServiceTracker, second_flags, track_counts
from .srtstats import SrtStats
from .store import Store
from .reporting import periods
from .worker import run_job


@dataclass
class StreamConfig:
    id: str
    name: str
    url: str
    interface: str = ""
    enabled: bool = True
    expected_bitrate_bps: int = 0
    bitrate_tolerance_percent: float = 15.0
    capture_seconds: int = 60
    df_limit_ms: float = 50.0
    pcr_jitter_limit_ms: float = 25.0
    pcr_accuracy_alarm: bool = True
    srt_latency_ms: int = 0
    link_mode: str = "caller"
    passphrase: str = ""
    encryption_bits: int = 0
    rist_buffer_ms: int = 0
    # TR 101 290 settings (cycle 23): the PCR limit (100 ms: TR 101 290 2.3a; 40: also report 40 to 100 ms as "other") and the
    # PSI profile ("atsc": no SDT required; "dvb": an absent SDT is an SDT_error).
    pcr_repetition_limit_ms: float = PCR_DVB_INTERVAL_MS
    psi_profile: str = DEFAULT_PSI_PROFILE


SO_TIMESTAMPNS = getattr(
    socket, "SO_TIMESTAMPNS", 35 if os.uname().sysname == "Linux" else None
)
SO_RXQ_OVFL = 40 if os.uname().sysname == "Linux" else None
IP_MULTICAST_ALL = 49 if os.uname().sysname == "Linux" else None
DEFAULT_RCVBUF_BYTES = 128 << 20
SRT_STALL_S = 10.0
SRT_BACKOFF_S = (1, 2, 5, 10, 30)
# "auto" prefers srt-live-transmit, which exposes libsrt link statistics; "ffmpeg" forces the FFmpeg receiver.
SRT_TOOL = "auto"
SRT_STATS_EVERY_PACKETS = 200
LINK_SCHEMES = {"srt", "rist"}
# Passed unencoded inside SRT URLs and on the ristreceiver command line, so URL delimiters are excluded.
PASSPHRASE_RE = re.compile(r"[A-Za-z0-9!$()*+,\-./:;<>@\[\]^_{|}~]+")
PASSPHRASE_LENGTH = {"srt": (10, 79), "rist": (1, 128)}
ENCRYPTION_BITS = {"srt": (0, 128, 192, 256), "rist": (128, 256)}
THUMBNAIL_SLOTS = threading.BoundedSemaphore(2)
THUMBNAIL_SECONDS = 5.0
THUMBNAIL_INTERVAL_S = 1.0
HISTORY_SECONDS = 3600
# Alarm events: at most one per (code, PID) every ALARM_REPEAT_S; repeats inside the window are summarised (count and,
# for counting alarms, the summed value) in the next event, or in a trailing event when the window ends (cycle 23 A10).
ALARM_REPEAT_S = 10.0
# Codes whose value is a count of things that happened (packets, errors); their suppressed values add up.
COUNTED_ALARMS = {"PACKET_LOSS", "RECEIVER_DROPS", "SRT_DROPPED", "RIST_LOST", "TS_SYNC_LOSS", "PAT_ERROR", "CC_ERROR",
                  "PMT_ERROR", "TRANSPORT_ERROR", "CRC_ERROR", "PCR_REPETITION_ERROR", "PCR_DISCONTINUITY_ERROR",
                  "PTS_ERROR", "SDT_ERROR", "SYNC_BYTE_ERROR", "PCR_INTERVAL_40MS", "TABLE_CRC_ERROR", "CAT_ERROR",
                  "BUFFER_ERROR", "NIT_ACTUAL_ERROR", "NIT_OTHER_ERROR", "SI_REPETITION_ERROR", "SDT_OTHER_ERROR",
                  "EIT_ACTUAL_ERROR", "EIT_OTHER_ERROR", "EIT_PF_ERROR", "RST_ERROR", "TDT_ERROR", "DATA_DELAY_ERROR"}
# Active alarm state (in memory, cycle 23 Q2): a condition is raised once it has been reported for ACTIVE_RAISE_S
# without a clean gap of ACTIVE_CLEAR_S, and cleared after ACTIVE_CLEAR_S without a report. Event history is unchanged.
ACTIVE_RAISE_S = 2.0
ACTIVE_CLEAR_S = 10.0
# FFmpeg cannot decode these from TS, so no preview is attempted.
UNDECODABLE_VIDEO = {"av1": "AV1 in TS: FFmpeg has no TS demuxer support for AV1",
                     "jpegxs": "JPEG XS: no decoder in the installed FFmpeg"}
MAX_RECORD_SECONDS = 24 * 3600
MIN_FREE_BYTES = 2 << 30
# Capture file names (cycle 23 U4d, Q3): server local time plus its UTC offset, e.g. la-20261111-134702-0500-buffer.ts. Names written
# before cycle 23 have no offset (la-20261111-134702-buffer.ts); CAPTURE_NAME matches both forms. Nothing in the monolith depends on
# the stamp (library listing, TS Analyzer and PQ work on any file name).
CAPTURE_NAME = re.compile(r"^(?P<stream>.+?)-(?P<date>\d{8})-(?P<time>\d{6})(?P<offset>[+-]\d{4})?-(?P<kind>buffer(?:-g[0-9a-f]{6})?|rec-[^.]*|trigger-[^.]*)\.ts$")


def capture_stamp(t: float | None = None) -> str:
    """`YYYYmmdd-HHMMSS+hhmm` (or -hhmm) in the server zone at t (now by default)."""
    local = time.localtime(t)
    offset = local.tm_gmtoff or 0
    sign = "-" if offset < 0 else "+"
    hours, minutes = divmod(abs(offset) // 60, 60)
    return f"{time.strftime('%Y%m%d-%H%M%S', local)}{sign}{hours:02d}{minutes:02d}"
CAPTURE_META_LIMITS = {"title": 120, "reference": 64, "description": 2000}


def clean_capture_meta(data: dict[str, Any]) -> dict[str, str]:
    """Name, ID and description of a capture; control characters are dropped, newlines kept in the description."""
    result = {}
    for key, limit in CAPTURE_META_LIMITS.items():
        value = data.get(key) or ""
        if not isinstance(value, str):
            raise ValueError(f"{key} must be text")
        keep = "\n" if key == "description" else ""
        value = "".join(
            c for c in value.replace("\r\n", "\n") if c in keep or c.isprintable()
        ).strip()
        if len(value) > limit:
            raise ValueError(f"{key} is longer than {limit} characters")
        result[key] = value
    return result


# Cycle 20 W1: extended media metadata (role, tags, encoder settings, raw format), shared by TS Analyzer, PQ and reports.
MEDIA_ROLES = ("reference", "encode", "capture", "other")
MEDIA_TAG_RE = re.compile(r"[A-Za-z0-9 _.:/+-]{1,32}")
MEDIA_MAX_TAGS = 16
MEDIA_MAX_SETTINGS = 24
MEDIA_SETTING_LIMITS = (32, 200)
RAW_SCANS = ("progressive", "tff", "bff")


def _plain_text(value: Any, name: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be text")
    value = "".join(c for c in value if c.isprintable()).strip()
    if len(value) > limit:
        raise ValueError(f"{name} is longer than {limit} characters")
    return value


def clean_media_meta(data: dict[str, Any], partial: bool = True) -> dict[str, Any]:
    """Validate the user-editable media metadata (design cycle 20, 2.1). With partial=True only the keys present
    are returned, so a caller can update just those; otherwise missing keys get their empty default.
    Unknown keys are refused. `clean_capture_meta` (pinned by media-catalog) is unchanged and used for the text fields."""
    if not isinstance(data, dict):
        raise ValueError("metadata must be an object")
    allowed = ("title", "reference", "description", "role", "tags", "settings", "raw")
    unknown = [key for key in data if key not in allowed]
    if unknown:
        raise ValueError(f"unknown field {unknown[0]}")
    result: dict[str, Any] = {}
    texts = clean_capture_meta({key: data.get(key) for key in CAPTURE_META_LIMITS})
    for key in CAPTURE_META_LIMITS:
        if key in data or not partial:
            result[key] = texts[key]
    if "role" in data or not partial:
        role = data.get("role") or ""
        if role not in ("", *MEDIA_ROLES):
            raise ValueError(f"role must be one of: {', '.join(MEDIA_ROLES)}")
        result["role"] = role
    if "tags" in data or not partial:
        result["tags"] = clean_media_tags(data.get("tags") or [])
    if "settings" in data or not partial:
        settings = data.get("settings") or []
        if not isinstance(settings, list):
            raise ValueError("encoder settings must be a list of [key, value] pairs")
        if len(settings) > MEDIA_MAX_SETTINGS:
            raise ValueError(f"at most {MEDIA_MAX_SETTINGS} encoder settings")
        pairs = []
        for item in settings:
            if isinstance(item, dict):
                item = [item.get("key", ""), item.get("value", "")]
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ValueError("encoder settings must be a list of [key, value] pairs")
            key = _plain_text(item[0], "encoder setting name", MEDIA_SETTING_LIMITS[0])
            value = _plain_text(item[1], f"encoder setting {key or 'value'}", MEDIA_SETTING_LIMITS[1])
            if key or value:
                if not key:
                    raise ValueError("every encoder setting needs a name")
                pairs.append([key, value])
        result["settings"] = pairs
    if "raw" in data or not partial:
        result["raw"] = clean_raw_format(data.get("raw") or {})
    return result


def clean_media_tags(tags: Any) -> list[str]:
    if not isinstance(tags, list):
        raise ValueError("tags must be a list")
    result: list[str] = []
    for tag in tags:
        if not isinstance(tag, str):
            raise ValueError("tags must be text")
        tag = " ".join(tag.split())
        if not tag:
            continue
        if not MEDIA_TAG_RE.fullmatch(tag):
            raise ValueError(f'tag "{tag[:40]}" is not allowed')
        if tag.casefold() not in {t.casefold() for t in result}:
            result.append(tag)
    if len(result) > MEDIA_MAX_TAGS:
        raise ValueError(f"at most {MEDIA_MAX_TAGS} tags")
    return result


def clean_raw_format(raw: Any) -> dict[str, Any]:
    """Header-less .yuv description: {} or {width, height, pix_fmt, fps, scan}."""
    if not isinstance(raw, dict):
        raise ValueError("raw format must be an object")
    if not raw:
        return {}
    unknown = [key for key in raw if key not in ("width", "height", "pix_fmt", "fps", "scan")]
    if unknown:
        raise ValueError(f"unknown raw format field {unknown[0]}")
    width, height = raw.get("width"), raw.get("height")
    if type(width) is not int or type(height) is not int or not (16 <= width <= 16384 and 16 <= height <= 16384):
        raise ValueError("raw format needs a width and height of 16 to 16384 pixels")
    pix_fmt = raw.get("pix_fmt")
    if not isinstance(pix_fmt, str) or not re.fullmatch(r"[a-z0-9_]{2,24}", pix_fmt):
        raise ValueError("raw format needs a pixel format such as yuv420p")
    fps = raw.get("fps")
    if isinstance(fps, str) and re.fullmatch(r"\d{1,6}/\d{1,6}", fps):
        numerator, denominator = (int(part) for part in fps.split("/"))
        rate = numerator / denominator if denominator else 0
    elif type(fps) in (int, float):
        rate = float(fps)
    else:
        rate = 0
    if not 1 <= rate <= 300:
        raise ValueError("raw format needs a frame rate of 1 to 300 (number or 30000/1001)")
    scan = raw.get("scan") or "progressive"
    if scan not in RAW_SCANS:
        raise ValueError(f"raw scan must be one of: {', '.join(RAW_SCANS)}")
    return {"width": width, "height": height, "pix_fmt": pix_fmt, "fps": fps, "scan": scan}
DEFAULT_MAX_RECORD_BYTES = 50 << 30
MAX_PENDING_BYTES = 256 << 20


def srt_url(url: str, latency_ms: int, microseconds: bool) -> str:
    """Apply the configured latency; FFmpeg takes SRT times in microseconds, libsrt tools in milliseconds."""
    parsed = urlparse(url)
    keys = {"latency", "rcvlatency", "peerlatency"}
    query = parse_qsl(parsed.query, keep_blank_values=True)
    if latency_ms:
        query = [(key, value) for key, value in query if key not in keys]
        query.append(
            ("latency", str(latency_ms * 1000 if microseconds else latency_ms))
        )
    elif not microseconds and any(
        key in keys and value.isdigit() and int(value) > 60000 for key, value in query
    ):
        # Written for FFmpeg (microseconds); no SRT latency is longer than 60 s.
        query = [
            (
                key,
                (
                    str(int(value) // 1000)
                    if key in keys and value.isdigit() and int(value) > 60000
                    else value
                ),
            )
            for key, value in query
        ]
    else:
        return url
    return urlunparse(parsed._replace(query=urlencode(query)))


def public_config(item: dict[str, Any]) -> dict[str, Any]:
    """Input settings as shown to clients: the passphrase is never sent back."""
    result = {key: value for key, value in item.items() if key != "passphrase"}
    result["passphrase_set"] = bool(item.get("passphrase"))
    return result


def srt_input_url(config: StreamConfig, microseconds: bool) -> str:
    """SRT URL for the receiver: latency, listener mode and (for srt-live-transmit) the passphrase."""
    url = srt_url(config.url, config.srt_latency_ms, microseconds)
    extra = []
    if config.link_mode == "listener":
        parsed = urlparse(url)
        if not parsed.hostname and microseconds:
            url = urlunparse(parsed._replace(netloc=f"0.0.0.0:{parsed.port}"))
        extra.append("mode=listener")
    if config.passphrase and not microseconds:
        extra.append(f"passphrase={config.passphrase}")
        if config.encryption_bits:
            extra.append(f"pbkeylen={config.encryption_bits // 8}")
    if not extra:
        return url
    return url + ("&" if "?" in url else "?") + "&".join(extra)


def rist_command(tool: str, config: StreamConfig, port: int) -> list[str]:
    """ristreceiver in main profile, delivering the stream to a private loopback UDP port."""
    parsed = urlparse(config.url)
    listener = config.link_mode == "listener"
    host = parsed.hostname or ("0.0.0.0" if listener else "")
    if ":" in host:
        host = f"[{host}]"
    params = [p for p in parsed.query.split("&") if p and not (config.rist_buffer_ms and p.startswith("buffer="))]
    if config.rist_buffer_ms:
        params.append(f"buffer={config.rist_buffer_ms}")
    url = f"rist://{'@' if listener else ''}{host}:{parsed.port}" + ("?" + "&".join(params) if params else "")
    command = [tool, "-p", "1", "-S", "1000", "-v", "6", "-i", url, "-o", f"udp://127.0.0.1:{port}"]
    if config.passphrase:
        command += ["-s", config.passphrase, "-e", str(config.encryption_bits)]
    return command


def link_settings(config: StreamConfig) -> StreamConfig:
    """Move mode and encryption out of an SRT/RIST URL into the input settings, then validate them."""
    parsed = urlparse(config.url)
    scheme = parsed.scheme.lower()
    names = {"mode": "mode", "passphrase": "secret", "pbkeylen": "bits"} if scheme == "srt" else {
        "secret": "secret", "aes-type": "bits"}
    found, keep = {}, []
    for part in (p for p in parsed.query.split("&") if p):
        key, _, value = part.partition("=")
        if key.lower() in names:
            found[names[key.lower()]] = value
        else:
            keep.append(part)
    if scheme == "rist" and "@" in parsed.netloc:
        found["mode"] = "listener"
    if found:
        config.url = urlunparse(parsed._replace(netloc=parsed.netloc.rpartition("@")[2], query="&".join(keep)))
    if "mode" in found:
        if found["mode"].lower() not in ("caller", "listener"):
            raise ValueError(f"{scheme.upper()} mode must be caller or listener")
        config.link_mode = found["mode"].lower()
    if "secret" in found:
        config.passphrase = found["secret"]
    if "bits" in found:
        if not found["bits"].isdigit():
            raise ValueError("encryption key length must be a number")
        config.encryption_bits = int(found["bits"]) * (8 if scheme == "srt" else 1)
    if config.link_mode not in ("caller", "listener"):
        raise ValueError("connection mode must be caller or listener")
    if type(config.passphrase) is not str or type(config.encryption_bits) is not int:
        raise ValueError("passphrase must be text and the key length a whole number")
    if config.passphrase:
        low, high = PASSPHRASE_LENGTH[scheme]
        if not low <= len(config.passphrase) <= high:
            raise ValueError(f"{scheme.upper()} passphrase must be {low} to {high} characters")
        if not PASSPHRASE_RE.fullmatch(config.passphrase):
            raise ValueError("passphrase may contain letters, digits and !$()*+,-./:;<>@[]^_{|}~ "
                             "(no spaces, quotes, &, #, ?, % or =)")
        if config.encryption_bits not in ENCRYPTION_BITS[scheme]:
            raise ValueError("RIST encryption must be AES-128 or AES-256" if scheme == "rist"
                             else "SRT key length must be auto, AES-128, AES-192 or AES-256")
    elif config.encryption_bits:
        raise ValueError("enter the passphrase to use encryption")
    if scheme == "rist":
        if type(config.rist_buffer_ms) is not int or not (
                config.rist_buffer_ms == 0 or 50 <= config.rist_buffer_ms <= 30000):
            raise ValueError("RIST buffer must be 0 (librist default, 1000 ms) or a whole number from 50 to 30000 ms")
    else:
        config.rist_buffer_ms = 0
    return config


def _complete_thumbnail(data: bytes, log: str) -> bytes:
    decoded = _showinfo(log)
    keys = [index for index, frame in enumerate(decoded) if frame["key"]]
    images = []
    position = 0
    while True:
        start = data.find(b"\xff\xd8", position)
        end = data.find(b"\xff\xd9", start + 2) if start >= 0 else -1
        if end < 0:
            break
        images.append(data[start:end + 2])
        position = end + 2
    if len(images) != len(keys):
        raise ValueError("thumbnail frame metadata does not match decoded images")
    for index, image in reversed(list(zip(keys, images))):
        if index + 1 < len(decoded):
            return image
    raise ValueError("waiting for a complete keyframe followed by another picture")


def join_multicast_group(sock: socket.socket, group: str, interface: str) -> None:
    if IP_MULTICAST_ALL is not None:
        sock.setsockopt(socket.IPPROTO_IP, IP_MULTICAST_ALL, 0)
    sock.setsockopt(
        socket.IPPROTO_IP,
        socket.IP_ADD_MEMBERSHIP,
        socket.inet_aton(group) + socket.inet_aton(interface),
    )


class _Recorder(threading.Thread):
    """Writes a recording on its own thread so disk latency can never stall the live receive loop."""

    def __init__(self, path: Path, preroll: list[bytes]) -> None:
        super().__init__(name=f"recorder-{path.name}", daemon=True)
        self.path = path
        self.preroll = preroll
        self.items: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self.pending = 0
        self.guard = threading.Lock()
        self.error = ""
        self.done = threading.Event()
        self.on_done = None

    def push(self, data: bytes) -> None:
        if self.error:
            return
        with self.guard:
            if self.pending > MAX_PENDING_BYTES:
                self.error = "disk too slow"
                return
            self.pending += len(data)
        self.items.put(data)

    def finish(self, on_done=None) -> None:
        self.on_done = on_done
        self.items.put(None)

    def run(self) -> None:
        try:
            with self.path.open("wb", buffering=1 << 20) as handle:
                for data in self.preroll:
                    handle.write(data)
                self.preroll = []
                while (data := self.items.get()) is not None:
                    handle.write(data)
                    with self.guard:
                        self.pending -= len(data)
        except OSError as exc:
            self.error = str(exc)
        try:
            if self.on_done and not self.error:
                self.on_done()
        finally:
            self.done.set()


OTHER_PIDS = -1


def condense_pids(
    samples: list[dict[str, Any]], names: dict[int, str], resolution: int
) -> dict[str, Any]:
    """Keep PSI/PMT-identified PIDs and merge unlisted or stale-history PIDs into one line."""
    totals: dict[int, float] = {}
    for sample in samples:
        for pid, rate in sample["pids"].items():
            totals[int(pid)] = totals.get(int(pid), 0) + rate
    count = max(len(samples), 1)
    keep = {pid for pid in totals if pid in names}
    others = set(totals) - keep
    out = []
    for sample in samples:
        pids = {
            int(pid): rate for pid, rate in sample["pids"].items() if int(pid) in keep
        }
        rest = sum(rate for pid, rate in sample["pids"].items() if int(pid) in others)
        if rest:
            pids[OTHER_PIDS] = rest
        out.append({**sample, "pids": pids})
    labels = dict(names)
    if others:
        labels[OTHER_PIDS] = f"{len(others)} unlisted/historical PID(s)"
    return {
        "resolution_s": resolution,
        "samples": out,
        "names": labels,
        "other_pids": sorted(others)[:200],
    }


def _pid_deltas(before: dict[Any, int], after: dict[Any, int]) -> list[tuple[int, int]]:
    deltas = [
        (int(pid), count - before.get(pid, before.get(str(pid), 0)))
        for pid, count in after.items()
    ]
    return sorted([d for d in deltas if d[1] > 0], key=lambda d: -d[1])


def _rate_interval(
    previous_arrival: float,
    last_arrival: float,
    loop_elapsed: float,
    use_arrival_time: bool = True,
) -> float:
    """Use kernel packet time when valid; otherwise measure the actual sampling interval."""
    if use_arrival_time and previous_arrival and last_arrival > previous_arrival:
        return last_arrival - previous_arrival
    return max(loop_elapsed, 0.001)


def network_interfaces() -> list[dict[str, str]]:
    result = []
    for _, name in socket.if_nameindex():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            packed = fcntl.ioctl(
                sock.fileno(), 0x8915, struct.pack("256s", name.encode()[:15])
            )
            address = socket.inet_ntoa(packed[20:24])
            result.append({"name": name, "address": address})
        except OSError:
            continue
        finally:
            sock.close()
    return result


def interface_address(value: str) -> str:
    if not value:
        return "0.0.0.0"
    try:
        socket.inet_aton(value)
        return value
    except OSError:
        pass
    for item in network_interfaces():
        if item["name"] == value:
            return item["address"]
    raise ValueError(f"interface {value!r} has no IPv4 address")


def _trigger_names(wanted: list[str] | None, code: str) -> bool:
    """Is `code` one of the types a recording is armed for? No list: every type except the checks that are new in 2.10.
    A code split off an old one also counts as that one."""
    if not wanted:
        return code not in tr101290.QUIET_CODES
    return code in wanted or tr101290.ALIASES.get(code) in wanted


class StreamWorker(threading.Thread):
    def __init__(self, config: StreamConfig, store: Store, capture_dir: Path) -> None:
        super().__init__(name=f"stream-{config.id}", daemon=True)
        self.config = config
        self.store = store
        self.capture_dir = capture_dir
        self.stop_event = threading.Event()
        self.network = urlparse(config.url).scheme.lower() in {"udp", "rtp"}
        limit = config.pcr_repetition_limit_ms
        self.analyzer = TsAnalyzer(
            network=self.network,
            pcr_repetition_limit_ms=limit if limit in PCR_REPETITION_LIMITS_MS else PCR_DVB_INTERVAL_MS,
            psi_profile=config.psi_profile if config.psi_profile in PSI_PROFILES else DEFAULT_PSI_PROFILE,
        )
        self.analyzer.pictures = service_info.Pictures()
        # 2.4.0: black, frozen and silent checks; None on a host without them (set_content is never called)
        self.content_check: content_check.Detector | None = None
        self.scrambled_seen: dict[int, int] = {}
        self.history: deque[dict[str, Any]] = deque(maxlen=HISTORY_SECONDS)
        self.minute_pids: dict[int, list[float]] = {}
        self.minute_started = time.time()
        self.minute_tr101290: dict[str, list[int]] = {}  # cycle 22 G3: code -> [priority, new errors this minute]
        self.timestamp_source: str | None = None
        self.recording: dict[str, Any] | None = None
        self.last_recording: dict[str, Any] | None = None
        self.last_recorder: _Recorder | None = None
        self.trigger: dict[str, Any] | None = None
        self.last_trigger: dict[str, Any] | None = None
        self.on_recording_done = None
        self.max_record_bytes = DEFAULT_MAX_RECORD_BYTES
        self.rcvbuf_requested = DEFAULT_RCVBUF_BYTES
        self.rcvbuf_bytes: int | None = None
        self.socket_drops = 0
        self.drops_seen = 0
        self.reconnects = 0
        self.aligner: SrtDeframer | None = None
        self.srt_stats: SrtStats | None = None
        self.rist_stats: RistStats | None = None
        self.srt_tool = ""
        self.resyncs_seen = 0
        self.thumbnail_jpeg: bytes | None = None
        self.thumbnail_at = 0.0
        self.thumbnail_attempt_at = 0.0
        self.thumbnail_pending = False
        self.thumbnail_error = ""
        self.thumbnail_lock = threading.Lock()
        self.last_packet_at = 0.0
        self.last_data_timestamp = 0.0
        self.receiver_lag_ms = 0.0
        self.receive_progress_at = time.monotonic()
        self.status = "starting"
        self.error = ""
        self.ring: deque[tuple[float, bytes]] = deque()
        self.lock = threading.Lock()
        self.last_sample: dict[str, Any] = self.analyzer.snapshot()
        self.last_alarm: dict[tuple[str, int | None], float] = {}
        # (code, pid) -> repeats suppressed since the last stored event: count, summed value, first/last time, last args
        self.suppressed: dict[tuple[str, int | None], dict[str, Any]] = {}
        # (code, pid) -> condition episode for the active alarm state (see ACTIVE_RAISE_S)
        self.conditions: dict[tuple[str, int | None], dict[str, Any]] = {}
        self.pid_missing: dict[int, float] = {}
        self.pid_unreferenced: list[int] = []
        self.scte35_index = 0
        # 2.2.0: one classification per second and the Down state machine; (PAT, PMT) sections counted at the last one
        self.service = ServiceTracker()
        self.psi_seen = (0, 0)

    def stop(self) -> None:
        self.stop_event.set()

    def set_content(self, settings: dict[str, Any]) -> None:
        if self.content_check is None:
            self.content_check = content_check.Detector(settings)
        else:
            self.content_check.configure(settings)

    def _content_second(self, packets: int) -> None:
        """One judgement of the picture and sound checks; `packets` arrived in this second."""
        detector = self.content_check
        if detector is None:
            return
        analyzer = self.analyzer
        numbers = sorted(set(analyzer.pmt_pids.values()))
        streams = [s for n in numbers for s in (analyzer.pmts.get(n) or {}).get("streams", [])
                   if s.get("kind") in ("video", "audio")]
        scrambled = {s["pid"]: analyzer.pid_scrambled.get(s["pid"], 0) for s in streams}
        encrypted = any(count > self.scrambled_seen.get(pid, 0) for pid, count in scrambled.items())
        self.scrambled_seen = scrambled
        alarms = detector.judge({
            "signal": packets > 0 or time.time() - self.last_packet_at <= 2.5,
            "tables": bool(numbers) and all(analyzer.pmts.get(n) for n in numbers),
            "programs": len(numbers), "encrypted": encrypted,
            "video": any(s["kind"] == "video" for s in streams), "audio": any(s["kind"] == "audio" for s in streams),
            "signature": tuple(sorted((s["pid"], s.get("stream_type")) for s in streams)),
        })
        for code, priority, message in alarms:
            self._alarm(priority, code, message)

    def run(self) -> None:
        try:
            scheme = urlparse(self.config.url).scheme.lower()
            if scheme in {"udp", "rtp"}:
                self._run_udp()
            elif scheme in LINK_SCHEMES:
                self._run_link(scheme)
            else:
                raise ValueError("URL scheme must be udp, rtp, srt or rist")
        except Exception as exc:
            self.status = "failed"
            self.error = str(exc)
            self._alarm(1, "INPUT_FAILED", self.error)
        finally:
            if self.content_check is not None:
                self.content_check.close()

    def _run_udp(self) -> None:
        parsed = urlparse(self.config.url)
        if not parsed.hostname or not parsed.port:
            raise ValueError("input URL requires host and port")
        address = interface_address(self.config.interface)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        is_multicast = bool(socket.inet_aton(parsed.hostname)[0] & 0xF0 == 0xE0)
        if is_multicast and IP_MULTICAST_ALL is not None:
            # Linux otherwise delivers every host-joined multicast group on this reused port to every socket.
            sock.setsockopt(socket.IPPROTO_IP, IP_MULTICAST_ALL, 0)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.rcvbuf_requested)
        # The kernel silently caps this at net.core.rmem_max, so report what was really granted.
        self.rcvbuf_bytes = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        kernel_ts = False
        if SO_TIMESTAMPNS:
            try:
                sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
                kernel_ts = True
            except OSError:
                pass
        count_drops = False
        if SO_RXQ_OVFL:
            try:
                sock.setsockopt(socket.SOL_SOCKET, SO_RXQ_OVFL, 1)
                count_drops = True
            except OSError:
                pass
        sock.bind(("", parsed.port))

        def read() -> tuple[bytes, float]:
            if not (kernel_ts or count_drops):
                data = sock.recv(65535)
                return data, time.time()
            data, ancillary, _, _ = sock.recvmsg(65535, 128)
            arrival = None
            for level, kind, payload in ancillary:
                if level != socket.SOL_SOCKET:
                    continue
                if kind == SO_TIMESTAMPNS and len(payload) >= 16:
                    seconds, nanos = struct.unpack("qq", payload[:16])
                    arrival = seconds + nanos / 1e9
                elif kind == SO_RXQ_OVFL and len(payload) >= 4:
                    self.socket_drops = struct.unpack("I", payload[:4])[0]
            return data, arrival if arrival is not None else time.time()

        try:
            if is_multicast:
                join_multicast_group(sock, parsed.hostname, address)
            sock.setblocking(False)
            self.status = "running"
            self.timestamp_source = "kernel" if kernel_ts else "application"
            self._receive(read, sock.fileno())
        finally:
            sock.close()

    def _run_link(self, protocol: str) -> None:
        if protocol == "srt":
            self.aligner = SrtDeframer()
            stats = self.srt_stats = SrtStats()
            session = self._srt_session
        else:
            stats = self.rist_stats = RistStats()
            session = self._rist_session
        failures = 0
        while not self.stop_event.is_set():
            started = time.monotonic()
            reason = session()
            if self.stop_event.is_set():
                break
            failures = 0 if time.monotonic() - started > 60 else failures + 1
            # A listener must be back quickly: the caller cannot connect while it is down.
            delay = SRT_BACKOFF_S[0 if self.config.link_mode == "listener" else min(failures, len(SRT_BACKOFF_S) - 1)]
            stats.disconnected()
            self.reconnects += 1
            self.status = "reconnecting"
            self.error = reason
            self._alarm(
                1,
                "INPUT_RECONNECT",
                f"{protocol.upper()} input lost ({reason}); reconnecting in {delay} s "
                f"(reconnect #{self.reconnects})",
            )
            # The gap is reported by INPUT_RECONNECT; do not count it again as CC or PCR errors.
            if self.aligner:
                self.aligner.reset()
            self.analyzer.reconnected()
            if self.content_check is not None:
                self.content_check.restart()
            deadline = time.monotonic() + delay
            while not self.stop_event.wait(min(1.0, max(0.0, deadline - time.monotonic()))):
                if time.monotonic() >= deadline:
                    break
                self._idle_sample()

    def _idle_sample(self) -> None:
        """Record 0 b/s while waiting to reconnect, so the outage is a drop rather than a gap in graphs."""
        # cycle 22: with no sample yet, a zero template (reports count the time as no signal, not as unknown)
        base = self.last_sample or {"packets": 0, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0,
                                    "pcr_interval_max_ms": 0.0}
        sample = {**base, **{column: None for column in Store.NETWORK_COLUMNS}}
        sample.update(sampled_at=time.time(), bitrate_bps=0.0, pid_bitrate={}, loss_ts_packets=0,
                      mlr_pps=0.0, socket_drops=0, socket_drops_total=self.socket_drops,
                      sample_interval_s=1.0, network={}, srt=None)
        video, audio = self._listed_pids()
        sample["ses_flags"] = self._track(sample["sampled_at"], second_flags(packets=0, video=video, audio=audio),
                                          video, audio, set())
        if getattr(self, "content_check", None) is not None:
            self._content_second(0)
        self._history(sample)
        self.store.metric(self.config.id, sample)

    def _listed_pids(self) -> tuple[set[int], set[int]]:
        """Video and audio PIDs of the last known PMT of every program the last PAT listed."""
        video: set[int] = set()
        audio: set[int] = set()
        for number in self.analyzer.pmt_pids.values():
            for stream in (self.analyzer.pmts.get(number) or {}).get("streams", []):
                if stream.get("kind") == "video":
                    video.add(stream["pid"])
                elif stream.get("kind") == "audio":
                    audio.add(stream["pid"])
        return video, audio

    def _track(self, ts: float, flags: int, video: set[int], audio: set[int], active: set[int]) -> int:
        with self.lock:
            self.service.update(ts, flags, track_counts(video, audio, active))
        return flags

    def _classify(self, previous: dict[str, Any], current: dict[str, Any], sample: dict[str, Any]) -> int:
        """`ses_flags` of the second between two analyzer snapshots (deltas, never totals)."""
        seen = (self.analyzer.pat_sections, self.analyzer.pmt_sections)
        pat, pmt = seen[0] > self.psi_seen[0], seen[1] > self.psi_seen[1]
        self.psi_seen = seen
        video, audio = self._listed_pids()
        before = previous["pid_packets"]
        active = {pid for pid, count in current["pid_packets"].items() if count > before.get(pid, 0)}
        flags = second_flags(
            packets=current["packets"] - previous["packets"],
            sync_errors=current["sync_errors"] - previous["sync_errors"],
            lost=sample["loss_ts_packets"],
            tei=current["tei_errors"] - previous["tei_errors"],
            cc=current["cc_errors"] - previous["cc_errors"],
            pat=pat, pmt=pmt, video=video, audio=audio, active=active,
            socket_drops=sample["socket_drops"],
        )
        return self._track(sample["sampled_at"], flags, video, audio, active)

    def _srt_session(self) -> str:
        tool = shutil.which("srt-live-transmit") if SRT_TOOL != "ffmpeg" else None
        stats_read = stats_write = None
        if tool:
            stats_read, stats_write = os.pipe()
            # -a:no exits on disconnect so the reconnect loop below raises INPUT_RECONNECT; -f = cumulative counters.
            command = [
                tool,
                "-a:no",
                "-f",
                f"-s:{SRT_STATS_EVERY_PACKETS}",
                "-pf:json",
                f"-statsout:/dev/fd/{stats_write}",
                "-ll:error",
                srt_input_url(self.config, False),
                "file://con",
            ]
            self.srt_tool = "srt-live-transmit"
        else:
            # "-f data" passes the SRT payload through byte-for-byte; "-f mpegts" would re-multiplex it
            # (new PIDs, continuity counters, PCR and tables), so errors would not match the source.
            command = [
                "ffmpeg",
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                *(
                    ["-passphrase", self.config.passphrase]
                    + (["-pbkeylen", str(self.config.encryption_bits // 8)] if self.config.encryption_bits else [])
                    if self.config.passphrase
                    else []
                ),
                "-f",
                "data",
                "-i",
                srt_input_url(self.config, True),
                "-map",
                "0",
                "-c",
                "copy",
                "-f",
                "data",
                "pipe:1",
            ]
            self.srt_tool = "FFmpeg"
        self.timestamp_source = f"none (SRT is re-buffered by {self.srt_tool})"
        try:
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                pass_fds=(stats_write,) if stats_write is not None else (),
            )
        except OSError as exc:
            if stats_read is not None:
                os.close(stats_read)
            return f"cannot start {self.srt_tool}: {exc}"
        finally:
            if stats_write is not None:
                os.close(
                    stats_write
                )  # the child holds its own copy; EOF on the read end then means it exited
        assert process.stdout is not None and process.stderr is not None
        stats_reader = None
        if stats_read is not None:

            def read_stats() -> None:
                with os.fdopen(stats_read, "rb") as handle:
                    for line in handle:
                        try:
                            self.srt_stats.feed(json.loads(line))
                        except (ValueError, AttributeError):
                            continue

            stats_reader = threading.Thread(
                target=read_stats, name=f"srt-stats-{self.config.id}", daemon=True
            )
            stats_reader.start()
        log: deque[str] = deque(maxlen=20)

        def drain() -> None:  # an unread stderr pipe fills up and blocks FFmpeg
            for line in iter(process.stderr.readline, b""):
                log.append(line.decode(errors="replace").strip())

        drainer = threading.Thread(
            target=drain, name=f"srt-log-{self.config.id}", daemon=True
        )
        drainer.start()
        fd = process.stdout.fileno()
        state = {"eof": False, "last": time.monotonic()}
        self.status = "connecting"

        def read() -> list[tuple[bytes, None]]:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                state["eof"] = True
                return []
            state["last"] = time.monotonic()
            self.status, self.error = "running", ""
            units = self.aligner.feed(chunk)
            if self.aligner.mode:
                self.timestamp_source = (
                    f"none (SRT is re-buffered by {self.srt_tool})"
                    + (
                        "; RTP/TS payload, RTP sequence numbers used for loss"
                        if self.aligner.mode == "rtp"
                        else ""
                    )
                )
            return [(unit, None) for unit in units]

        def ended() -> str | None:
            if state["eof"] or process.poll() is not None:
                process.wait()
                detail = next(
                    (
                        line
                        for line in reversed(log)
                        if line and not line.startswith("Media path:")
                    ),
                    "",
                )
                if detail:
                    return f"{self.srt_tool} exited with code {process.returncode}: {detail}"
                if process.returncode == 0 and self.srt_tool == "srt-live-transmit":
                    return (
                        "connection closed by the peer"
                        if self.status == "running"
                        else "no response from the SRT peer"
                    )
                return f"{self.srt_tool} exited with code {process.returncode}"
            waiting = self.status == "connecting" and self.config.link_mode == "listener"
            if not waiting and time.monotonic() - state["last"] > SRT_STALL_S:
                return f"no data for {SRT_STALL_S:g} s"
            return None

        try:
            return self._receive(read, fd, ended) or "stopped"
        finally:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stdout.close()
            drainer.join(timeout=2)  # finishes at EOF now that the receiver has exited
            process.stderr.close()
            if stats_reader:
                stats_reader.join(timeout=2)

    def _rist_session(self) -> str:
        tool = shutil.which("ristreceiver")
        self.srt_tool = "ristreceiver"
        self.timestamp_source = "none (RIST is re-buffered by ristreceiver)"
        if not tool:
            return "ristreceiver is not installed (package rist-tools)"
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.rcvbuf_requested)
        self.rcvbuf_bytes = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        count_drops = False
        if SO_RXQ_OVFL:
            try:
                sock.setsockopt(socket.SOL_SOCKET, SO_RXQ_OVFL, 1)
                count_drops = True
            except OSError:
                pass
        sock.bind(("127.0.0.1", 0))
        sock.setblocking(False)
        try:
            process = subprocess.Popen(
                rist_command(tool, self.config, sock.getsockname()[1]),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
            )
        except OSError as exc:
            sock.close()
            return f"cannot start ristreceiver: {exc}"
        assert process.stdout is not None
        log: deque[str] = deque(maxlen=20)

        def drain() -> None:  # statistics and log share one pipe; an unread pipe blocks ristreceiver
            for raw in iter(process.stdout.readline, b""):
                line = raw.decode(errors="replace").strip()
                flow = parse_rist_line(line)
                if flow is not None:
                    self.rist_stats.feed(flow)
                elif "[ERROR]" in line or "[WARNING]" in line:
                    log.append(line.split("] ", 1)[-1])

        drainer = threading.Thread(target=drain, name=f"rist-log-{self.config.id}", daemon=True)
        drainer.start()
        state = {"last": time.monotonic(), "started": time.monotonic()}
        self.status = "connecting"

        def read() -> list[tuple[bytes, None]]:
            units: list[tuple[bytes, None]] = []
            while len(units) < 500:
                try:
                    if count_drops:
                        data, ancillary, _, _ = sock.recvmsg(65535, 64)
                        for level, kind, payload in ancillary:
                            if level == socket.SOL_SOCKET and kind == SO_RXQ_OVFL and len(payload) >= 4:
                                self.socket_drops = struct.unpack("I", payload[:4])[0]
                    else:
                        data = sock.recv(65535)
                except BlockingIOError:
                    break
                units.append((data, None))
            if units:
                state["last"] = time.monotonic()
                self.status, self.error = "running", ""
            return units

        def crypto_problem() -> str:
            text = " ".join(log)
            if "without keysize" in text:
                return "the sender encrypts the stream: set its passphrase and AES key length on this input"
            if "Malformed packet" in text or "NONCE" in text:
                return "cannot decrypt the stream: check that the passphrase and AES key length match the sender"
            return ""

        def ended() -> str | None:
            if process.poll() is not None:
                drainer.join(timeout=2)
                detail = log[-1] if log else ""
                return f"ristreceiver exited with code {process.returncode}" + (f": {detail}" if detail else "")
            now = time.monotonic()
            if self.status == "running":
                if now - state["last"] > SRT_STALL_S:
                    return f"no data for {SRT_STALL_S:g} s"
            elif now - state["started"] > SRT_STALL_S:
                problem = crypto_problem()
                if self.config.link_mode == "caller":
                    detail = next((line for line in reversed(log) if line), "")
                    return problem or "no response from the RIST sender" + (f" ({detail})" if detail else "")
                self.error = problem  # a listener keeps waiting for the sender
            return None

        try:
            return self._receive(read, sock.fileno(), ended) or "stopped"
        finally:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            drainer.join(timeout=2)
            process.stdout.close()
            sock.close()

    def _receive(self, read, fd: int | None = None, ended=None) -> str | None:
        last_tick = time.monotonic()
        previous = self.analyzer.snapshot()
        previous_rate_timestamp = self.last_data_timestamp
        self.psi_seen = (self.analyzer.pat_sections, self.analyzer.pmt_sections)
        while not self.stop_event.is_set():
            if ended and (reason := ended()):
                return reason
            self.receive_progress_at = time.monotonic()
            # Drain everything queued so arrival timestamps are not delayed by loop overhead.
            batch: list[tuple[bytes, float | None]] = []
            try:
                ready, _, _ = (
                    select.select([fd], [], [], 0.5)
                    if fd is not None
                    else ([True], [], [])
                )
                while ready and len(batch) < 2000:
                    item = read()
                    if isinstance(
                        item, list
                    ):  # stream readers return zero or more framed units per read
                        batch.extend(item)
                        break
                    if not item[0]:
                        break
                    batch.append(item)
                    if not self.network:
                        break
            except BlockingIOError:
                pass
            for data, arrival in batch:
                if not data:
                    continue
                now = time.time()
                self.last_packet_at = now
                self.analyzer.feed_datagram(data, arrival if self.network else None)
                raw = strip_rtp(data) or data
                if raw[:1] != b"\x47":
                    continue  # RTCP or non-TS datagram: nothing to capture
                if self.content_check is not None:
                    self.content_check.feed(raw)
                self.last_data_timestamp = arrival if arrival is not None else now
                if self.timestamp_source == "kernel" and arrival is not None:
                    self.receiver_lag_ms = max(0.0, (now - arrival) * 1000)
                with self.lock:
                    self.ring.append((now, raw))
                if self.recording:
                    self._record(raw, now)
            if self.recording:
                self._check_recording()
            if batch:
                with self.lock:
                    cutoff = time.time() - self.config.capture_seconds
                    while self.ring and self.ring[0][0] < cutoff:
                        self.ring.popleft()
            now_mono = time.monotonic()
            if now_mono - last_tick >= 1.0:
                elapsed = now_mono - last_tick
                rate_elapsed = _rate_interval(
                    previous_rate_timestamp,
                    self.last_data_timestamp,
                    elapsed,
                    self.timestamp_source == "kernel",
                )
                if self.aligner and self.aligner.resyncs > self.resyncs_seen:
                    for _ in range(self.aligner.resyncs - self.resyncs_seen):
                        self.analyzer.sync_errors += 1
                        self.analyzer._error("TS_sync_loss")
                    self.resyncs_seen = self.aligner.resyncs
                current = self.analyzer.snapshot()
                sample = dict(current)
                sample["sampled_at"] = time.time()
                sample["bitrate_bps"] = (
                    (current["bytes"] - previous["bytes"]) * 8 / rate_elapsed
                )
                sample["pid_bitrate"] = {
                    pid: (count - previous["pid_packets"].get(pid, 0))
                    * 1504
                    / rate_elapsed
                    for pid, count in current["pid_packets"].items()
                    if count > previous["pid_packets"].get(pid, 0)
                }
                datagrams = max(current["rtp_packets"] - previous["rtp_packets"], 1)
                ts_per_datagram = (
                    (current["packets"] - previous["packets"]) / datagrams
                    if current["rtp_packets"]
                    else 7
                )
                rtp_lost = current["rtp_loss"] - previous["rtp_loss"]
                cc_lost = current["cc_missing_packets"] - previous["cc_missing_packets"]
                lost = max(cc_lost, round(rtp_lost * ts_per_datagram))
                dropped, self.drops_seen = (
                    (self.socket_drops - self.drops_seen) & 0xFFFFFFFF,
                    self.socket_drops,
                )
                sample.update(
                    {
                        "loss_ts_packets": lost,
                        "mlr_pps": lost / elapsed,
                        "socket_drops": dropped,
                        "socket_drops_total": self.socket_drops,
                        "receiver_lag_ms": (
                            self.receiver_lag_ms
                            if self.timestamp_source == "kernel"
                            else None
                        ),
                        "sample_interval_s": elapsed,
                        "telemetry_drops": getattr(self.store, "dropped", 0),
                        "network": (
                            self.analyzer.net.close_window()
                            if self.analyzer.net
                            else {}
                        ),
                        "timestamp_source": getattr(self, "timestamp_source", None),
                    }
                )
                if (
                    not current["pid_packets"].get(0x1FFF)
                    and "pcr_ac_ns" in sample["network"]
                ):
                    # PCR_AC assumes constant rate; a TS without null stuffing is VBR.
                    sample["network"].pop("pcr_ac_ns")
                    sample["network"]["pcr_ac_note"] = "n/a: VBR TS (no null packets)"
                sample["ses_flags"] = self._classify(previous, current, sample)
                self.last_sample = sample
                if self.receiver_lag_ms > 500:
                    self._alarm(
                        2,
                        "RECEIVER_BACKLOG",
                        f"Receiver is {self.receiver_lag_ms:.0f} ms behind kernel packet arrival; monitor-side processing is falling behind",
                        value=self.receiver_lag_ms,
                    )
                self._history(sample)
                self._check_alarms(previous, sample)
                self._content_second(current["packets"] - previous["packets"])
                if self.srt_stats and self.srt_tool == "srt-live-transmit":
                    srt_delta = self.srt_stats.tick(time.time())
                    sample["srt"] = self.srt_stats.latest_point()
                    if srt_delta["packetsDropped"]:
                        self._alarm(
                            1,
                            "SRT_DROPPED",
                            f"{srt_delta['packetsDropped']} SRT packet(s) not recovered in time "
                            "(retransmission arrived after the latency window); consider a higher SRT latency",
                            value=srt_delta["packetsDropped"],
                        )
                if self.rist_stats:
                    rist_delta = self.rist_stats.tick(
                        time.time(), self.config.rist_buffer_ms or RIST_DEFAULT_BUFFER_MS
                    )
                    sample["srt"] = self.rist_stats.latest_point()
                    if rist_delta["packetsDropped"]:
                        self._alarm(
                            1,
                            "RIST_LOST",
                            f"{rist_delta['packetsDropped']} RIST packet(s) not recovered in time "
                            "(retransmission missed the buffer window); consider a larger RIST buffer",
                            value=rist_delta["packetsDropped"],
                        )
                self.store.metric(self.config.id, sample)
                for event in self.analyzer.scte35[self.scte35_index :]:
                    self.store.scte35(self.config.id, event)
                    self._maybe_trigger("scte35", event.get("command", ""))
                self.scte35_index = len(self.analyzer.scte35)
                if len(self.analyzer.scte35) > 1000:
                    del self.analyzer.scte35[:500]
                    self.scte35_index = len(self.analyzer.scte35)
                previous = current
                previous_rate_timestamp = self.last_data_timestamp
                last_tick = now_mono
        self.status = "stopped"
        if self.recording:
            self._finish_recording("input stopped")

    def _history(self, sample: dict[str, Any]) -> None:
        now = time.time()
        with self.lock:
            self.history.append(
                {
                    "t": round(now, 3),
                    "ts": round(sample["bitrate_bps"]),
                    "pids": {pid: round(v) for pid, v in sample["pid_bitrate"].items()},
                }
            )
        for pid, value in sample["pid_bitrate"].items():
            self.minute_pids.setdefault(pid, []).append(value)
        if now - self.minute_started >= 60:
            # Divide by the minute's length, not by the seconds a PID was present, so sporadic PIDs are not inflated.
            seconds = max(now - self.minute_started, 1.0)
            self.store.pid_metrics(
                self.config.id,
                now,
                {pid: sum(v) / seconds for pid, v in self.minute_pids.items()},
            )
            if self.minute_tr101290 and hasattr(self.store, "tr101290_minute"):  # exact counts for reports (cycle 22)
                self.store.tr101290_minute(self.config.id, now, {c: tuple(v) for c, v in self.minute_tr101290.items()})
            self.minute_pids, self.minute_started, self.minute_tr101290 = {}, now, {}

    def pid_names(self) -> dict[int, str]:
        names = {
            0: "PAT",
            1: "CAT",
            0x10: "NIT",
            0x11: "SDT",
            0x12: "EIT",
            0x14: "TDT/TOT",
            0x1FFB: "ATSC PSIP",
            0x1FFF: "Null",
        }
        names.update(
            {
                pid: f"PMT program {number}"
                for pid, number in self.analyzer.pmt_pids.items()
            }
        )
        names.update(
            {
                pid: info["stream_type_name"]
                for pid, info in self.analyzer.streams.items()
            }
        )
        return names

    def bitrate_history(self, seconds: int) -> dict[str, Any]:
        cutoff = time.time() - seconds
        with self.lock:
            samples = [s for s in self.history if s["t"] >= cutoff]
        return condense_pids(samples, self.pid_names(), 1)

    def pid_stats(self, seconds: int) -> dict[str, Any]:
        cutoff = time.time() - seconds
        with self.lock:
            samples = [s for s in self.history if s["t"] >= cutoff]
        if not samples:
            return {
                "seconds": seconds,
                "samples": 0,
                "span_s": 0,
                "ts": None,
                "pids": [],
            }

        def summary(values: list[float]) -> dict[str, float]:
            return {
                "now": values[-1],
                "min": min(values),
                "avg": sum(values) / len(values),
                "max": max(values),
            }

        pids = set().union(*(s["pids"] for s in samples))
        rows = [
            {"pid": pid, **summary([s["pids"].get(pid, 0) for s in samples])}
            for pid in pids
        ]
        return {
            "seconds": seconds,
            "samples": len(samples),
            "span_s": round(samples[-1]["t"] - samples[0]["t"], 1),
            "ts": summary([s["ts"] for s in samples]),
            "pids": sorted(rows, key=lambda row: -row["avg"]),
        }

    def srt_report(self) -> dict[str, Any]:
        if self.rist_stats:
            return {**self.rist_stats.report(self.config.rist_buffer_ms), "tool": "ristreceiver"}
        if not self.srt_stats:
            raise ValueError("this input is not an SRT or RIST input")
        if self.srt_tool != "srt-live-transmit":
            return {
                "available": False,
                "tool": self.srt_tool or "starting",
                "reason": "SRT link statistics need srt-live-transmit (package srt). This input is received with "
                "FFmpeg, which does not expose libsrt counters; only StreamInsight's own loss counters are shown.",
            }
        return {
            **self.srt_stats.report(self.config.srt_latency_ms),
            "protocol": "SRT",
            "tool": self.srt_tool,
        }

    def clear_history(self) -> None:
        with self.lock:
            self.history.clear()
        self.minute_pids, self.minute_started = {}, time.time()
        self.last_alarm.clear()
        self.suppressed.clear()
        self.conditions.clear()

    def _check_alarms(self, previous: dict[str, Any], current: dict[str, Any]) -> None:
        if current.get("socket_drops", 0) > 0:
            self._alarm(
                1,
                "RECEIVER_DROPS",
                f"Linux dropped {current['socket_drops']} UDP datagram(s) inside this receiver; monitor-side socket overflow",
                value=current["socket_drops"],
            )
        if not self.last_packet_at or time.time() - self.last_packet_at > 2.5:
            self._alarm(1, "NO_SIGNAL", "No input packets for more than 2.5 seconds")
        delta = current.get("loss_ts_packets", 0)
        if delta > 0:
            source = (
                "RTP sequence gaps"
                if current["rtp_loss"] > previous["rtp_loss"]
                else "continuity-counter gaps"
            )
            local = current.get("socket_drops", 0)
            note = (
                (
                    f"; MONITOR-SIDE: this server's own UDP receive buffer ({(self.rcvbuf_bytes or 0) / (1 << 20):.1f} MiB) overflowed and the "
                    f"kernel dropped {local} datagram(s) - check host CPU load and net.core.rmem_max"
                )
                if local
                else ""
            )
            gaps = _pid_deltas(
                previous.get("cc_errors_by_pid", {}),
                current.get("cc_errors_by_pid", {}),
            )
            where = (
                (" on " + ", ".join(self._pid_label(pid) for pid, _ in gaps[:3]))
                if gaps
                else ""
            )
            self._alarm(
                1,
                "PACKET_LOSS",
                f"{delta} TS packets lost in the last second (from {source}){where}; "
                f"MLR {current['mlr_pps']:.1f} pkt/s{note}",
                value=delta,
                pid=gaps[0][0] if len(gaps) == 1 else None,
            )
        net = current.get("network") or {}
        if net.get("df_ms", 0) > self.config.df_limit_ms:
            self._alarm(
                2,
                "MDI_DELAY_FACTOR",
                f"MDI delay factor {net['df_ms']:.1f} ms exceeds {self.config.df_limit_ms:g} ms: "
                "packets arrive in bursts; receivers need that much extra de-jitter buffer",
                value=net["df_ms"],
            )
        if net.get("pcr_oj_ms", 0) > self.config.pcr_jitter_limit_ms:
            self._alarm(
                3,
                "PCR_JITTER",
                f"PCR overall jitter {net['pcr_oj_ms']:.1f} ms exceeds "
                f"{self.config.pcr_jitter_limit_ms:g} ms (PCR arrival vs. PCR value) on {self._pid_label(self.analyzer.pcr_pid)}",
                value=net["pcr_oj_ms"],
                pid=self.analyzer.pcr_pid,
            )
        if self.config.pcr_accuracy_alarm and net.get("pcr_ac_ns", 0) > 500:
            self._alarm(
                2,
                "PCR_ACCURACY",
                f"PCR accuracy {net['pcr_ac_ns']:.0f} ns exceeds ±500 ns on {self._pid_label(self.analyzer.pcr_pid)} "
                "(TR 101 290 2.4; assumes constant-bitrate TS)",
                value=net["pcr_ac_ns"],
                pid=self.analyzer.pcr_pid,
            )
        presence = self.analyzer.pid_presence(time.time())
        self.pid_missing, self.pid_unreferenced = presence["missing"], presence["unreferenced"]
        exact = (("PID_ERROR", 1, len(self.pid_missing)), ("UNREFERENCED_PID", 3, len(self.pid_unreferenced)),
                 ("PCR_ACCURACY", 2, int(self.config.pcr_accuracy_alarm and net.get("pcr_ac_ns", 0) > 500)))
        for code, urgency, count in exact:      # one per PID and second
            if count:
                self.minute_tr101290.setdefault(code, [urgency, 0])[1] += count
        for pid, age in sorted(self.pid_missing.items()):
            self._alarm(
                1,
                "PID_ERROR",
                f"No packets for {age:.1f} s on {self._pid_label(pid)}, which the PMT references "
                f"(TR 101 290 1.6; limit {PID_TIMEOUT_S:g} s for video and audio)",
                value=age,
                pid=pid,
            )
        for pid in self.pid_unreferenced[:5]:
            self._alarm(
                3,
                "UNREFERENCED_PID",
                f"PID {pid} (0x{pid:04X}) carries packets but no PAT/PMT references it (TR 101 290 3.4)",
                pid=pid,
            )
        before = {item["code"]: item["count"] for item in previous.get("tr101290", [])}
        current["sync_lost"] = any(item["code"] == "TS_sync_loss" and item["count"] > before.get(item["code"], 0)
                                   for item in current.get("tr101290", []))
        for item in current.get("tr101290", []):
            delta = item["count"] - before.get(item["code"], 0)
            if delta <= 0:
                continue
            code = item["code"].upper()
            if code == "SYNC_BYTE_ERROR" and current.get("sync_lost"):
                continue                        # 1.2 is not raised in a second with 1.1
            self.minute_tr101290.setdefault(code, [item["priority"], 0])[1] += delta
            per_pid = _pid_deltas(
                previous.get("error_pids", {}).get(item["code"], {}),
                current.get("error_pids", {}).get(item["code"], {}),
            )
            if not per_pid:
                self._alarm(
                    item["priority"],
                    code,
                    f"{item['description']} ({delta} new)",
                    value=delta,
                )
                continue
            # One alarm per affected PID so it can be filtered by PID; a burst over many PIDs is summarised.
            for pid, count in per_pid[:5]:
                self._alarm(
                    item["priority"],
                    code,
                    f"{item['description']} on {self._pid_label(pid)} ({count} new)",
                    value=count,
                    pid=pid,
                )
            if len(per_pid) > 5:
                rest = per_pid[5:]
                self._alarm(
                    item["priority"],
                    code,
                    f"{item['description']} on {len(rest)} more PID(s) "
                    f"({sum(n for _, n in rest)} new): {', '.join(str(p) for p, _ in rest[:10])}",
                    value=sum(n for _, n in rest),
                )
        expected = self.config.expected_bitrate_bps
        if expected:
            error = abs(current["bitrate_bps"] - expected) / expected * 100
            if error > self.config.bitrate_tolerance_percent:
                self._alarm(
                    3,
                    "BITRATE",
                    f"Bitrate {current['bitrate_bps'] / 1e6:.2f} Mb/s differs from the expected "
                    f"{expected / 1e6:.2f} Mb/s by {error:.1f}%",
                    value=current["bitrate_bps"],
                )
        now = time.time()
        self._flush_suppressed(now)
        self._expire_conditions(now)

    def _pid_label(self, pid: int | None) -> str:
        if pid is None:
            return "PCR PID"
        name = self.pid_names().get(pid)
        return f"PID {pid} (0x{pid:04X}){' ' + name if name else ''}"

    def _alarm(
        self,
        priority: int,
        code: str,
        message: str,
        value: float | int | None = None,
        pid: int | None = None,
    ) -> None:
        self._maybe_trigger("alarm", code, priority)
        now = time.time()
        key = (code, pid)
        self._observe(key, priority, message, now)
        if now - self.last_alarm.get(key, 0) < ALARM_REPEAT_S:
            held = self.suppressed.get(key)
            if held is None:
                held = self.suppressed[key] = {"count": 0, "value": 0, "first": now}
            held["count"] += 1
            if code in COUNTED_ALARMS and isinstance(value, (int, float)):
                held["value"] += value
            held.update(last=now, priority=priority, message=message, last_value=value)
            return
        held = self.suppressed.pop(key, None)
        if held:
            since = f"+{held['count']} repeat(s) since the previous alarm {now - self.last_alarm.get(key, now):.0f} s ago"
            if code in COUNTED_ALARMS and isinstance(value, (int, float)):
                value = value + held["value"]
                message += f" ({since}; {value:g} in total)"
            else:
                message += f" ({since})"
        self.last_alarm[key] = now
        self.store.alarm(self.config.id, priority, code, message, pid=pid, value=value)

    def _flush_suppressed(self, now: float) -> None:
        """Store the summary of repeats that stopped inside their rate-limit window; otherwise they would be lost."""
        for key, held in list(self.suppressed.items()):
            if now - self.last_alarm.get(key, 0) < ALARM_REPEAT_S:
                continue
            del self.suppressed[key]
            code, pid = key
            span = held["last"] - held["first"]
            counted = code in COUNTED_ALARMS and isinstance(held["last_value"], (int, float))
            value = held["value"] if counted else held["last_value"]
            total = f"; {value:g} in total" if counted else ""
            self.last_alarm[key] = now
            self.store.alarm(
                self.config.id,
                held["priority"],
                code,
                f"{held['message']} ({held['count']} repeat(s) over {span:.0f} s after the previous alarm{total})",
                pid=pid,
                value=value,
            )

    def _observe(self, key: tuple[str, int | None], priority: int, message: str, now: float) -> None:
        condition = self.conditions.get(key)
        if condition is None or now - condition["last"] >= ACTIVE_CLEAR_S:
            condition = self.conditions[key] = {"code": key[0], "pid": key[1], "since": now, "count": 0,
                                                "raised_at": None}
        condition.update(last=now, priority=priority, message=message)
        condition["count"] += 1
        if condition["raised_at"] is None and now - condition["since"] >= ACTIVE_RAISE_S - 1e-3:
            condition["raised_at"] = now

    def _expire_conditions(self, now: float) -> None:
        for key, condition in list(self.conditions.items()):
            if now - condition["last"] >= ACTIVE_CLEAR_S:
                del self.conditions[key]

    def active_alarms(self, now: float | None = None) -> list[dict[str, Any]]:
        """Conditions raised now: reported for ACTIVE_RAISE_S and not yet clean for ACTIVE_CLEAR_S (cycle 23 A10)."""
        now = time.time() if now is None else now
        rows = [
            {
                "code": c["code"],
                "pid": c["pid"],
                "priority": c["priority"],
                "message": c["message"],
                "since": round(c["since"], 3),
                "last_seen": round(c["last"], 3),
                "raised_at": round(c["raised_at"], 3),
                "reports": c["count"],
            }
            for c in list(self.conditions.values())
            if c["raised_at"] is not None and now - c["last"] < ACTIVE_CLEAR_S
        ]
        return sorted(rows, key=lambda r: (r["priority"], r["since"], r["code"], r["pid"] if r["pid"] is not None else -1))

    def capture(
        self,
        name: str | None = None,
        since: float | None = None,
        until: float | None = None,
        name_suffix: str = "",
    ) -> Path:
        """Rolling buffer snapshot. since/until/name_suffix (cycle 30) cut a window [since, until] for a group snapshot."""
        self.capture_dir.mkdir(parents=True, exist_ok=True)
        if name:
            filename = name
        elif until is None and not name_suffix:
            filename = f"{self.config.id}-{capture_stamp()}-buffer.ts"
        else:
            filename = f"{self.config.id}-{capture_stamp(until)}-buffer{name_suffix}.ts"
        path = self.capture_dir / Path(filename).name
        with self.lock:
            chunks = [
                data
                for stamp, data in self.ring
                if (since is None or stamp >= since) and (until is None or stamp <= until)
            ]  # copy references only; write outside the lock
        with path.open("wb") as handle:
            for data in chunks:
                handle.write(data)
        return path

    def capture_in_use(self, path: str) -> bool:
        target = Path(path).resolve()
        recording, recorder = self.recording, self.last_recorder
        return bool(
            recording
            and Path(recording["path"]).resolve() == target
            or recorder
            and not recorder.done.is_set()
            and recorder.path.resolve() == target
        )

    # ------------------------------------------------------------ recording
    def start_recording(
        self,
        duration_s: float | None,
        include_buffer: bool,
        analyze: bool,
        pre_s: float | None = None,
        kind: str = "manual",
        reason: str | None = None,
        start_at: float | None = None,
        name_suffix: str = "",
        group: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """start_at / name_suffix / group (cycle 30): a group member starts its file with the ring packets stamped at or
        after start_at (minus pre_s with include_buffer) and ends at start_at + duration_s; without them nothing changes."""
        if self.status != "running":
            raise ValueError("input is not running")
        if duration_s is not None and not 1 <= duration_s <= MAX_RECORD_SECONDS:
            raise ValueError(
                f"duration must be between 1 s and {MAX_RECORD_SECONDS // 3600} h"
            )
        self.capture_dir.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(self.capture_dir).free < MIN_FREE_BYTES:
            raise ValueError("not enough free disk space in the capture directory")
        with self.lock:
            if self.recording:
                raise ValueError("a recording is already running on this input")
            preroll: list[bytes] = []
            measured: dict[str, Any] = {}
            if start_at is not None:
                cutoff = start_at - (pre_s or 0.0 if include_buffer else 0.0)
                kept = [(stamp, data) for stamp, data in self.ring if stamp >= cutoff]
                preroll = [data for _, data in kept]
                first = next((stamp for stamp, _ in kept if stamp >= start_at), None)
                oldest = self.ring[0][0] if self.ring else None
                measured = {
                    "start_at": start_at,
                    "first_packet_at": first,
                    "cmd_latency_ms": round((time.time() - start_at) * 1000, 1),
                    "backfill_short_ms": (
                        round((oldest - cutoff) * 1000) if oldest is not None and oldest > cutoff + 0.05 else 0
                    ),
                    "stop_late_ms": 0,
                    "pre_roll_s": round(max(0.0, start_at - kept[0][0]), 3) if kept and kept[0][0] < start_at else 0,
                    "stop_at": start_at + duration_s if duration_s else None,
                    "last_stamp": None,
                    "group": dict(group or {}),
                }
                if group is not None and group.get("t0") is None:
                    measured["group"]["t0"] = start_at
            elif include_buffer:
                cutoff = time.time() - pre_s if pre_s is not None else 0.0
                preroll = [data for stamp, data in self.ring if stamp >= cutoff]
            stamp = capture_stamp()
            if start_at is not None:
                stamp = capture_stamp(start_at)
            if kind == "trigger":
                slug = "".join(
                    c if c.isalnum() else "-" for c in (reason or "event")
                ).strip("-")[:40]
                name = f"{self.config.id}-{stamp}-trigger-{slug}{name_suffix}.ts"
            else:
                name = f"{self.config.id}-{stamp}-rec-{int(duration_s) if duration_s else 'manual'}{'s' if duration_s else ''}{name_suffix}.ts"
            path = self.capture_dir / name
            recorder = _Recorder(path, preroll)
            recorder.start()
            buffered = sum(len(data) for data in preroll)
            self.recording = {
                "path": path,
                "recorder": recorder,
                "started": start_at if start_at is not None else time.time(),
                "duration_s": duration_s,
                "bytes": buffered,
                "buffered_bytes": buffered,
                "analyze": analyze,
                "stop": None,
                "kind": kind,
                "reason": reason,
                **measured,
            }
        return self.recording_state()

    def stop_recording(self, stop_at: float | None = None, reason: str | None = None) -> dict[str, Any]:
        """stop_at / reason (cycle 30): end on a cut in the near future (packets stamped at or after it are not written),
        so every member of a group ends on the same instant; a cut already in the past stops at once (stop_late_ms)."""
        with self.lock:
            if not self.recording:
                raise ValueError("no recording is running on this input")
            if stop_at is not None and stop_at > time.time():
                self.recording["stop_after"] = stop_at
                self.recording["stop_reason"] = reason or "stopped manually"
                self.recording["stop_at"] = (
                    stop_at if self.recording.get("stop_at") is None else min(stop_at, self.recording["stop_at"])
                )
            else:
                if stop_at is not None:
                    self.recording["stop_late_ms"] = round((time.time() - stop_at) * 1000)
                self.recording["stop"] = reason or "stopped manually"
        if self.status != "running":
            self._finish_recording("stopped manually")
        deadline = time.time() + (5 if stop_at is None else 5 + max(0.0, stop_at - time.time()))
        while self.recording and time.time() < deadline:
            time.sleep(0.05)
        if self.last_recorder:
            self.last_recorder.done.wait(
                60
            )  # file is complete and analysis has been queued
        return self.last_recording or {}

    def _record(self, data: bytes, stamp: float | None = None) -> None:
        recording = self.recording
        stop_at = recording.get("stop_at")  # group members only: packets at or after the cut are not written
        if stop_at is not None and stamp is not None and stamp >= stop_at:
            return
        recording["recorder"].push(data)
        recording["bytes"] += len(data)
        if stamp is not None and "start_at" in recording:
            recording["last_stamp"] = stamp
            if recording["first_packet_at"] is None and stamp >= recording["start_at"]:
                recording["first_packet_at"] = stamp

    def _check_recording(self) -> None:
        recording = self.recording
        now = time.time()
        reason = recording["stop"]
        if not reason and recording["recorder"].error:
            reason = f"write error: {recording['recorder'].error}"
        if (
            not reason
            and recording["duration_s"]
            and now - recording["started"] >= recording["duration_s"]
        ):
            reason = "duration reached"
        if not reason and recording.get("stop_after") and now >= recording["stop_after"]:
            reason = recording["stop_reason"]
        if not reason and recording["bytes"] >= self.max_record_bytes:
            reason = f"size limit {self.max_record_bytes / (1 << 30):.1f} GiB reached"
        if not reason and now - recording.get("disk_checked", 0) > 5:
            recording["disk_checked"] = now
            if shutil.disk_usage(self.capture_dir).free < MIN_FREE_BYTES:
                reason = "low disk space"
        if reason:
            self._finish_recording(reason)

    def _finish_recording(self, reason: str) -> None:
        with self.lock:
            recording, self.recording = self.recording, None
        if not recording:
            return
        recorder = recording["recorder"]
        info = {
            "path": str(recording["path"]),
            "name": recording["path"].name,
            "started": recording["started"],
            "ended": time.time(),
            "duration_s": recording["duration_s"],
            "bytes": recording["bytes"],
            "reason": reason,
            "analysis_id": None,
            "kind": recording.get("kind", "manual"),
            "trigger_reason": recording.get("reason"),
            "pre_roll_bytes": recording.get("buffered_bytes", 0),
        }
        if "start_at" in recording:
            info["group"] = recording["group"]
            info["measured"] = self._measured(recording, reason)
        self.last_recording, self.last_recorder = info, recorder
        trigger = self.trigger
        if trigger and info["kind"] == "trigger":
            trigger["last_end"] = info["ended"]

        def analyze() -> None:  # runs on the writer thread once the file is complete
            if recording["analyze"] and self.on_recording_done and recording["bytes"]:
                try:
                    info["analysis_id"] = self.on_recording_done(recording["path"])
                except Exception as exc:
                    info["analysis_error"] = str(exc)

        recorder.finish(analyze)
        if "start_at" in recording:
            self._group_event("group_ended", self._group_info(
                recording["group"], name=info["name"], path=info["path"], reason=reason,
                early=capturegroup.is_early_end(reason), bytes=info["bytes"], measured=info["measured"],
            ))

    @staticmethod
    def _measured(recording: dict[str, Any], reason: str) -> dict[str, Any]:
        start = recording["start_at"]
        first = recording["first_packet_at"]
        return {
            "t0": start,
            "t_end": recording["last_stamp"],
            "pre_roll_s": recording["pre_roll_s"],
            "first_packet_at": first,
            "start_skew_ms": round((first - start) * 1000, 1) if first is not None else None,
            "cmd_latency_ms": recording["cmd_latency_ms"],
            "clock_offset_ms": 0.0,
            "backfill_short_ms": recording["backfill_short_ms"],
            "stop_late_ms": recording["stop_late_ms"],
            "end_reason": reason,
            "trigger_reason": recording.get("reason"),
        }

    def _group_info(self, group: dict[str, Any], **fields: Any) -> dict[str, Any]:
        return {"stream_id": self.config.id, "group": group, **fields}

    def _group_event(self, kind: str, info: dict[str, Any]) -> None:
        """Tell the process that owns this worker (receiver telemetry pipe) about a group event; a bare worker ignores it."""
        emit = getattr(self.store, "emit", None)
        if emit:
            emit(kind, info)

    def group_heartbeat_info(self) -> dict[str, Any] | None:
        """What a running/armed group member says about itself every few seconds; None outside a group."""
        recording, trigger = self.recording, self.trigger
        group = capturegroup.group_of(recording) or capturegroup.group_of(trigger)
        if not group:
            return None
        return self._group_info(
            group, state="recording" if capturegroup.group_of(recording) else "armed",
            bytes=(recording or {}).get("bytes", 0),
        )

    def recording_state(self) -> dict[str, Any] | None:
        recording = self.recording
        if not recording:
            return None
        elapsed = time.time() - recording["started"]
        return {
            "path": str(recording["path"]),
            "name": recording["path"].name,
            "started": recording["started"],
            "elapsed_s": round(elapsed, 1),
            "duration_s": recording["duration_s"],
            "bytes": recording["bytes"],
            "remaining_s": (
                round(max(0.0, recording["duration_s"] - elapsed), 1)
                if recording["duration_s"]
                else None
            ),
            "analyze": recording["analyze"],
            "kind": recording.get("kind", "manual"),
            "trigger_reason": recording.get("reason"),
            **(
                {
                    "group": recording["group"],
                    "cmd_latency_ms": recording["cmd_latency_ms"],
                    # seconds without a packet while the group records (the UI shows "no data for N s" above 2 s)
                    **(
                        {"no_data_s": round(time.time() - self.last_packet_at, 1)}
                        if self.last_packet_at and time.time() - self.last_packet_at > 2
                        else {}
                    ),
                }
                if "start_at" in recording
                else {}
            ),
        }

    def thumbnail_profile(self) -> dict[str, Any]:
        pat = self.analyzer.pat
        programs = pat.get("programs", []) if pat else []
        if not pat:
            return {"eligible": False, "reason": "Waiting for PAT"}
        if len(programs) != 1:
            return {"eligible": False, "reason": f"MPTS: {len(programs)} programs"}
        number = programs[0]["program_number"]
        pmt = self.analyzer.pmts.get(number)
        if not pmt:
            return {"eligible": False, "reason": "Waiting for PMT"}
        videos = [item for item in pmt["streams"] if item["kind"] == "video"]
        if len(videos) != 1:
            return {
                "eligible": False,
                "reason": f"Expected one video PID; found {len(videos)}",
            }
        video = videos[0]
        if video.get("codec") in UNDECODABLE_VIDEO:
            return {"eligible": False, "reason": UNDECODABLE_VIDEO[video["codec"]]}
        return {
            "eligible": True,
            "program": number,
            "pid": video["pid"],
            "name": video["stream_type_name"],
        }

    def request_thumbnail(self) -> dict[str, Any]:
        profile = self.thumbnail_profile()
        if not profile["eligible"]:
            return {**profile, "pending": False, "at": self.thumbnail_at}
        now = time.time()
        with self.thumbnail_lock:
            if (
                not self.thumbnail_pending
                and now - self.thumbnail_attempt_at >= THUMBNAIL_INTERVAL_S
            ):
                self.thumbnail_pending = True
                self.thumbnail_attempt_at = now
                threading.Thread(
                    target=self._make_thumbnail,
                    name=f"thumb-{self.config.id}",
                    daemon=True,
                ).start()
            return {
                **profile,
                "pending": self.thumbnail_pending,
                "at": self.thumbnail_at,
                "age_s": (
                    round(max(0, now - self.thumbnail_at), 1)
                    if self.thumbnail_at
                    else None
                ),
                "error": self.thumbnail_error,
            }

    def thumbnail(self) -> bytes | None:
        with self.thumbnail_lock:
            return self.thumbnail_jpeg

    def _make_thumbnail(self) -> None:
        if not THUMBNAIL_SLOTS.acquire(blocking=False):
            with self.thumbnail_lock:
                self.thumbnail_pending = False
            return
        path = None
        try:
            cutoff = time.time() - THUMBNAIL_SECONDS
            with self.lock:
                chunks = [data for stamp, data in self.ring if stamp >= cutoff]
            if not chunks:
                return
            handle = tempfile.NamedTemporaryFile(
                prefix="streamscope-thumb-", suffix=".ts", delete=False
            )
            path = Path(handle.name)
            with handle:
                for data in chunks:
                    handle.write(data)
            binary = shutil.which("ffmpeg")
            if not binary:
                raise ValueError("ffmpeg not installed")
            nice = shutil.which("nice")
            command = [
                binary,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "info",
                "-threads",
                "2",
                "-err_detect",
                "careful",
                "-fflags",
                "+discardcorrupt",
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-an",
                "-sn",
                "-vf",
                "showinfo@out,select=eq(key\\,1),scale=480:-2:flags=fast_bilinear",
                "-fps_mode",
                "passthrough",
                "-q:v",
                "7",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "pipe:1",
            ]
            if nice:
                command = [nice, "-n", "10", *command]
            result = subprocess.run(
                command, capture_output=True, timeout=15, check=False
            )
            log = result.stderr.decode(errors="replace")
            if result.returncode:
                detail = result.stderr.decode(errors="replace").strip().splitlines()
                raise ValueError(
                    detail[-1]
                    if detail
                    else "no decodable video frame in recent buffer"
                )
            image = _complete_thumbnail(result.stdout, log)
            with self.thumbnail_lock:
                self.thumbnail_jpeg = image
                self.thumbnail_at = time.time()
                self.thumbnail_error = ""
        except Exception as exc:
            with self.thumbnail_lock:
                self.thumbnail_error = str(exc)
        finally:
            if path:
                path.unlink(missing_ok=True)
            with self.thumbnail_lock:
                self.thumbnail_pending = False
            THUMBNAIL_SLOTS.release()

    # ------------------------------------------------------------ trigger capture
    def arm_trigger(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Keep the rolling buffer and start recording when SCTE-35, an alarm or packet loss occurs."""
        if self.status != "running":
            raise ValueError("input is not running")
        scte35, alarm, loss = (
            bool(spec.get("scte35")),
            bool(spec.get("alarm")),
            bool(spec.get("packet_loss")),
        )
        group = spec.get("group")
        follower = bool(group) and group.get("role") == "follower"  # cycle 30: a follower only saves when the leader fires
        if not (scte35 or alarm or loss or follower):
            raise ValueError("choose at least one trigger condition")
        pre_s, post_s = float(spec.get("pre_s", 30)), float(spec.get("post_s", 60))
        if not 0 <= pre_s <= self.config.capture_seconds:
            raise ValueError(
                f"pre-roll must be between 0 and {self.config.capture_seconds} s, the input's rolling buffer; "
                "raise 'Rolling capture' in the input settings for more"
            )
        if not 1 <= post_s <= MAX_RECORD_SECONDS:
            raise ValueError(
                f"capture after the trigger must be between 1 s and {MAX_RECORD_SECONDS // 3600} h"
            )
        commands = [str(c) for c in spec.get("scte35_commands") or []]
        unknown = [c for c in commands if c not in SPLICE_COMMANDS.values()]
        if unknown:
            raise ValueError(f"unknown SCTE-35 command: {', '.join(unknown)}")
        priority = int(spec.get("alarm_priority", 2))
        if priority not in (1, 2, 3):
            raise ValueError("alarm priority must be 1, 2 or 3")
        cooldown = float(spec.get("cooldown_s", 0))
        if cooldown < 0:
            raise ValueError("cooldown cannot be negative")
        self.trigger = {
            "scte35": scte35,
            "scte35_commands": commands,
            "alarm": alarm,
            "alarm_priority": priority,
            "alarm_codes": [str(c).upper() for c in spec.get("alarm_codes") or []],
            "packet_loss": loss,
            "pre_s": pre_s,
            "post_s": post_s,
            "analyze": bool(spec.get("analyze", True)),
            "rearm": bool(spec.get("rearm", False)),
            "cooldown_s": cooldown,
            "armed_at": time.time(),
            "fired": 0,
            "last_fire": 0.0,
            "last_end": 0.0,
        }
        if group:
            self.trigger["group"] = dict(group)
        return self.trigger_state()

    def disarm_trigger(self) -> dict[str, Any] | None:
        self.trigger = None
        return self.trigger_state()

    def trigger_state(self) -> dict[str, Any] | None:
        return dict(self.trigger) if self.trigger else None

    def _maybe_trigger(self, kind: str, code: str, priority: int | None = None) -> None:
        trigger = self.trigger
        if not trigger or self.recording:
            return
        if code in content_check.ALARM_CODES and code not in (trigger.get("alarm_codes") or []):
            return  # 2.4.0 trial: a content fault records only for a trigger that names its code
        now = time.time()
        # the wait between captures counts from the end of the previous capture (it used to count from its start, so
        # any capture longer than the wait re-fired at once on a recurring alarm and the input never left recording)
        if now - max(trigger["last_fire"], trigger.get("last_end", 0.0)) < trigger["cooldown_s"]:
            return
        reason = None
        if kind == "scte35":
            if trigger["scte35"] and (
                not trigger["scte35_commands"] or code in trigger["scte35_commands"]
            ):
                reason = f"SCTE-35 {code}"
        elif trigger["packet_loss"] and code == "PACKET_LOSS":
            reason = "packet loss"
        elif (
            trigger["alarm"]
            and priority is not None
            and priority <= trigger["alarm_priority"]
            and _trigger_names(trigger.get("alarm_codes"), code)
        ):
            reason = f"alarm {code}"
        if not reason:
            return
        group = trigger.get("group")
        try:
            if group:
                state = self.start_recording(
                    trigger["post_s"], True, trigger["analyze"], pre_s=trigger["pre_s"], kind="trigger",
                    reason=reason, start_at=now, name_suffix=capturegroup.name_suffix(group["id"]), group=group,
                )
            else:
                state = self.start_recording(
                    trigger["post_s"],
                    True,
                    trigger["analyze"],
                    pre_s=trigger["pre_s"],
                    kind="trigger",
                    reason=reason,
                )
        except ValueError as exc:
            trigger["last_error"] = str(exc)
            return
        trigger.pop("last_error", None)
        trigger["fired"] += 1
        trigger["last_fire"] = now
        self.last_trigger = {"reason": reason, "at": now, "recording": state["name"]}
        if not trigger["rearm"]:
            self.trigger = None
        if group:
            self._group_event("group_fired", self._group_info(
                group, t=now, reason=reason, pre_s=trigger["pre_s"], post_s=trigger["post_s"],
                rearm=trigger["rearm"], by=group.get("index", 0),
            ))

    def group_fire(self, t: float, reason: str, pre_s: float, post_s: float, rearm: bool = False,
                   group_id: str | None = None) -> dict[str, Any] | None:
        """A sibling's trigger fired at t: save [t - pre_s, t + post_s] from this ring (cycle 30). A member that is already
        recording keeps its own window and notes the missed fire."""
        trigger = self.trigger
        group = trigger.get("group") if trigger else None
        if not trigger or not group or (group_id and group["id"] != group_id):
            raise ValueError("no trigger is armed on this input for this group")
        if self.recording:
            trigger["last_error"] = f"missed fire at {time.strftime('%H:%M:%S', time.localtime(t))} (already recording)"
            return None
        try:
            state = self.start_recording(
                post_s, True, trigger["analyze"], pre_s=pre_s, kind="trigger", reason=reason, start_at=t,
                name_suffix=capturegroup.name_suffix(group["id"]), group=group,
            )
        except ValueError as exc:
            trigger["last_error"] = str(exc)
            raise
        trigger.pop("last_error", None)
        trigger["fired"] += 1
        trigger["last_fire"] = t
        self.last_trigger = {"reason": reason, "at": t, "recording": state["name"]}
        if not rearm:
            self.trigger = None
        return state

    def tr101290_states(self) -> dict[str, Any]:
        """TR 101 290 numbers that are not checked on this channel as it is (2.10.0); the page says why."""
        states = self.analyzer.si.states()
        if urlparse(self.config.url).scheme in LINK_SCHEMES or (
                self.analyzer.packets and not self.analyzer.pid_packets.get(0x1FFF)):
            states["2.4"] = "needs_cbr"
        elif not self.config.pcr_accuracy_alarm:
            states["2.4"] = "off"
        return {"v": 1, "states": states}

    def state(self) -> dict[str, Any]:
        with self.lock:
            service = self.service.snapshot()
        info = service_info.build(self.analyzer)
        return {
            **({"content": self.content_check.snapshot()} if self.content_check else {}),
            **({"service_info": info} if info else {}),
            "service": service,
            "receive_loop_age_s": (
                round(time.monotonic() - self.receive_progress_at, 3)
                if self.status == "running"
                else 0.0
            ),
            **public_config(asdict(self.config)),
            "status": self.status,
            "error": self.error,
            "last_packet_at": self.last_packet_at,
            "metrics": self.last_sample,
            "buffer_seconds": (
                max(0.0, self.ring[-1][0] - self.ring[0][0])
                if len(self.ring) > 1
                else 0.0
            ),
            "recording": self.recording_state(),
            "last_recording": self.last_recording,
            "trigger": self.trigger_state(),
            "last_trigger": self.last_trigger,
            "rcvbuf_bytes": self.rcvbuf_bytes,
            "socket_drops_total": self.socket_drops,
            "reconnects": self.reconnects,
            "thumbnail": self.thumbnail_profile(),
            "pid_names": self.pid_names(),
            "scte35_pids": sorted(
                pid
                for pid, info in self.analyzer.streams.items()
                if info.get("kind") == "scte35"
            ),
            "active_alarms": self.active_alarms(),
            "pid_missing": dict(self.pid_missing),
            "pid_unreferenced": list(self.pid_unreferenced),
            "tr101290": self.tr101290_states(),
            "srt_tool": self.srt_tool or None,
            "srt": (
                self.srt_stats.summary
                if self.srt_stats and self.srt_tool == "srt-live-transmit"
                else self.rist_stats.summary if self.rist_stats else None
            ),
        }


def record_content_changes(keys: dict[str, tuple[set[str], set[str]]], streams: list[dict[str, Any]], store: Any,
                           now: float) -> int:
    """One CONTENT_CHANGED alarm record per change of `content.differences` (2.4.0), for the single application and for a
    Kubernetes probe. A change must be there at two checks, and counts as over only when a comparison no longer finds it.
    `keys` holds (seen, recorded) differences per input between calls; `streams` are status items."""
    written = 0
    for item in streams:
        content = item.get("content")
        if content is None or "differences" not in content:
            continue
        current = {d["key"]: d for d in content["differences"]}
        seen, recorded = keys.get(item["id"], (set(), set()))
        new = [d for key, d in current.items() if key in seen and key not in recorded]
        if new:
            store.alarm(item["id"], 2, "CONTENT_CHANGED", " ".join(d["text"] for d in new)[:500],
                        pid=new[0]["pid"] if len(new) == 1 else None, timestamp=now)
            written += 1
        keys[item["id"]] = (set(current), (recorded & set(current)) | {d["key"] for d in new})
    for gone in set(keys) - {item["id"] for item in streams}:
        del keys[gone]
    return written


class MonitorManager:
    def __init__(self, config_path: str | Path) -> None:
        self.config_path = Path(config_path)
        self.settings = json.loads(self.config_path.read_text())
        self.capture_dir = Path(self.settings["capture_dir"])
        self.upload_dir = Path(
            self.settings.get("upload_dir", self.capture_dir / "uploads")
        )
        self.cache_dir = Path(
            self.settings.get(
                "cache_dir", Path(self.settings["database"]).parent / "cache"
            )
        )
        # cycle 24 (restart-only): the thread count in cache keys; worker subprocesses inherit it
        from . import media as _media
        _media.KEY_THREADS = int(self.settings.get("cache_key_threads") or 4)
        os.environ["STREAMSCOPE_CACHE_KEY_THREADS"] = str(_media.KEY_THREADS)
        self.media_roots = [
            p.resolve()
            for p in (
                self.capture_dir,
                self.upload_dir,
                *(Path(d) for d in self.settings.get("media_dirs", [])),
            )
        ]
        self.store = Store(
            self.settings["database"], int(self.settings.get("retention_days", 30))
        )
        self.workers: dict[str, ProcessWorker] = {}
        self.thumbnail_slots = max(1, min(4, (os.cpu_count() or 1) // 4))
        self.progress: dict[int, float] = {}
        self.audio_jobs: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()
        self.health_sampler = HealthSampler(
            {
                "Captures": self.capture_dir,
                "Uploads": self.upload_dir,
                "Database": Path(self.settings["database"]).parent,
                "Cache": self.cache_dir,
            },
            store=self.store,
            receivers=lambda: self.streams(),
            storage=StorageScanner(
                storage_spec(self.settings, self.capture_dir, self.upload_dir, self.cache_dir),
                interval_s=float(self.settings.get("storage_scan_interval_s", 300)),
                timeout_s=float(self.settings.get("storage_scan_timeout_s", 60)),
                max_entries=int(self.settings.get("storage_scan_max_entries", 2_000_000)),
            ),
            telemetry_window_s=float(self.settings.get("telemetry_recent_s", 600)),
        )
        self.notifier = Notifier(
            Path(
                self.settings.get("notifications_file")
                or Path(self.settings["database"]).parent / "notifications.json"
            ),
            self.streams,
        )
        self.notifier.incidents = lambda: self.store.list_incidents("all", 200)     # 2.7.0: incident messages
        self.store.listeners.append(self.notifier.submit)
        # Cycle 22: live-stream reports (rollup of the 1 s samples, scheduler, runs): streamscope/reporting/api.py
        from .reporting.api import ReportService

        self.reports = ReportService(self)
        self.groups: dict[str, dict[str, Any]] = {}  # cycle 30: running or armed capture groups (coordinator state)
        self._content_keys: dict[str, tuple[set[str], set[str]]] = {}  # 2.4.0: (seen, recorded) differences per input
        self._content_at = 0.0
        self._idle_since: dict[str, float] = {}
        self._idle_failed: set[str] = set()
        self._idle_stop = threading.Event()

    def start(self) -> None:
        global SRT_TOOL
        SRT_TOOL = (
            "ffmpeg"
            if self.settings.get("srt_receiver", "auto") == "ffmpeg"
            else "auto"
        )
        self.notifier.start()
        self.health_sampler.start()
        self.reports.start()
        threading.Thread(target=self._idle_loop, name="idle-samples", daemon=True).start()
        threading.Thread(target=self._group_loop, name="capture-groups", daemon=True).start()
        for item in self.settings.get("streams", []):
            config = StreamConfig(**item)
            if config.enabled:
                self._start_worker(config)

    def begin_shutdown(self) -> None:
        self.notifier.begin_shutdown()
        for worker in list(self.workers.values()):
            worker.stop_event.set()

    def stop(self) -> None:
        self.begin_shutdown()
        self._idle_stop.set()
        self.reports.stop()
        self.health_sampler.stop()
        for worker in list(self.workers.values()):
            worker.stop()
        for worker in list(self.workers.values()):
            worker.join(timeout=15)
        self.notifier.stop()

    # Cycle 22 (design 3.1): an enabled input whose receiver failed, is starting or still connecting (an SRT/RIST caller
    # that never connected) stores no samples, so reports would read the time as unknown (monitor not running). The
    # manager stores 0 b/s for it about every 2 s instead (no signal). A receiver restart counts only when it follows a
    # failure of the input; graphs show a drop instead of a gap, as for reconnects.
    IDLE_STATUSES = ("failed", "starting", "connecting")
    IDLE_GRACE_S = 3.0

    def _idle_loop(self) -> None:
        while not self._idle_stop.wait(1.0):
            try:
                self.idle_samples(time.time())
                self.content_alarms(time.time())
            except Exception:  # noqa: BLE001 - never stop the loop for one odd receiver state
                pass
            try:
                self.apply_content_settings()
            except Exception:  # noqa: BLE001
                pass

    def idle_samples(self, now: float) -> int:
        written = 0
        for stream_id, worker in list(self.workers.items()):
            if worker.stop_event.is_set():
                continue
            status = worker.state().get("status")
            if status == "failed":
                self._idle_failed.add(stream_id)
            elif status in ("running", "reconnecting", "stopped"):
                self._idle_failed.discard(stream_id)
            idle = status in self.IDLE_STATUSES or (status == "restarting" and stream_id in self._idle_failed)
            if not idle:
                self._idle_since.pop(stream_id, None)
                continue
            since = self._idle_since.setdefault(stream_id, now)
            if now - since < self.IDLE_GRACE_S or now - self.store.last_metric.get(stream_id, 0.0) < 2.0:
                continue
            last = worker.state().get("metrics") or {}
            self.store.metric(stream_id, {
                "sampled_at": now, "bitrate_bps": 0.0, "packets": int(last.get("packets") or 0),
                **{key: int(last.get(key) or 0) for key in ("cc_errors", "tei_errors", "sync_errors", "rtp_loss")},
                "pcr_interval_max_ms": 0.0, "loss_ts_packets": 0, "mlr_pps": 0.0, "socket_drops": 0, "sample_interval_s": 1.0,
                "ses_flags": NO_SIGNAL,
            })
            written += 1
        for stream_id in list(self._idle_since):
            if stream_id not in self.workers:
                self._idle_since.pop(stream_id, None)
        return written

    # 2.4.0: black, frozen and silent checks. `content_check` false in config.json: this host does not check;
    # `content_check_limit`: channels checked at once (trial).
    def _content_settings(self) -> dict[str, dict[str, Any]]:
        """What each running input's receiver should have now (content_check.worker_settings)."""
        saved = self._saved_settings("content")
        zone = periods.server_zone(self.settings)
        limit = int(self.settings.get("content_check_limit", content_check.DEFAULT_LIMIT))
        ids = [item.get("id") for item in self.settings.get("streams", []) if item.get("id") in self.workers]
        wanting = [i for i in ids if content_check.settings_of(saved.get(i))["enabled"]]
        running = {i for i in wanting if (self.workers[i].settings.get("content") or {}).get("blocked", True) is None
                   and self.workers[i].settings["content"].get("enabled")}
        admitted = content_check.admit(wanting, running, limit)
        return {i: content_check.worker_settings(saved.get(i), zone,
                                                 None if i in admitted else content_check.limit_reason(limit)) for i in ids}

    def apply_content_settings(self) -> None:
        if not self.settings.get("content_check", True):
            return
        for stream_id, wanted in self._content_settings().items():
            worker = self.workers.get(stream_id)
            if worker is not None and worker.settings.get("content") != wanted:
                worker.set_content(wanted)

    def _start_worker(self, config: StreamConfig) -> None:
        worker = ProcessWorker(
            config,
            self.store,
            self.capture_dir,
            self.settings,
            self.analyze_async,
            self.thumbnail_slots,
        )
        worker.on_group_event = lambda kind, info, _id=config.id: self._group_event(_id, kind, info)
        self.workers[config.id] = worker
        if self.settings.get("content_check", True):
            worker.settings["content"] = self._content_settings()[config.id]
        worker.start()

    def streams(self) -> list[dict[str, Any]]:
        configured = {item["id"]: item for item in self.settings.get("streams", [])}
        items = [
            (
                self.workers[stream_id].state()
                if stream_id in self.workers
                else {
                    **public_config(item),
                    "status": "restarting" if item.get("enabled", True) else "disabled",
                }
            )
            for stream_id, item in configured.items()
        ]
        expected = self._saved_settings("expected")
        for item in items:
            if self.settings.get("content_check", True) and item.get("id") not in self.workers:
                item["content"] = content_check.off_state()     # no receiver: the input is off
            service_info.attach(item, expected.get(item.get("id")))
        return items

    def _saved_settings(self, key: str) -> dict[str, Any]:
        """One key of the saved channel settings, per channel (the channel_settings table of channel_settings.SqliteSettings)."""
        try:
            with self.store.lock:
                rows = self.store.db.execute("SELECT stream_id, data FROM channel_settings").fetchall()
        except Exception:  # noqa: BLE001 - no table yet (nothing saved); the status must answer in any case
            return {}
        return {row[0]: channel_settings.decode(row[1])[1].get(key) for row in rows}

    # 2.4.0: one CONTENT_CHANGED alarm record per change. A change must be there at two checks, and counts as over only when
    # a comparison no longer finds it, so a short loss of signal or a restarted receiver does not record it again.
    CONTENT_CHECK_S = 5.0

    def content_alarms(self, now: float) -> int:
        if now - self._content_at < self.CONTENT_CHECK_S:
            return 0
        self._content_at = now
        return record_content_changes(self._content_keys, self.streams(), self.store, now)

    # /api/status (cycle 23 W4): per input the recent telemetry loss (cycle 19 tracker) and the errors of the last 15 minutes; `lite`
    # leaves out what only input Details and the analyzer views read (per-PID packet counts, PES timing, error PIDs, PID names).
    ERROR_WINDOW_S = 900
    LITE_METRICS = ("pid_packets", "pes_timing", "error_pids")
    LITE_STATE = ("pid_names",)

    def _error_windows(self, ids: list[str], now: float) -> dict[str, dict[str, int]]:
        with self.lock:
            cached = getattr(self, "_error_cache", None)
        if cached and now - cached[0] < 4.0 and set(ids) <= cached[2]:
            return cached[1]
        try:
            counts = self.store.error_windows(ids, now - self.ERROR_WINDOW_S)
        except Exception:  # noqa: BLE001 - /api/status must answer even when the store cannot (the cards then show since-start totals)
            counts = {}
        with self.lock:
            self._error_cache = (now, counts, set(ids))
        return counts

    def status(self, lite: bool = False) -> dict[str, Any]:
        now = time.time()
        streams = self.streams()
        telemetry = self.health_sampler.telemetry
        errors = self._error_windows([item["id"] for item in streams if item.get("status") != "disabled"], now)
        for item in streams:
            item["telemetry_drops_recent"] = telemetry.recent(item["id"], now)
            item["telemetry_drops_last_at"] = telemetry.last_at(item["id"])
            window = errors.get(item["id"])
            if window is not None:
                item["cc_errors_15m"] = window["cc_errors"]
                item["sync_errors_15m"] = window["sync_errors"]
            reports = getattr(self, "reports", None)  # 2.3.0: maintenance is a label, the status stays real
            planned = reports.calendar.planned(item["id"], now) if reports else None
            item["channel"] = channel_status.derive(item, now, planned=planned)  # 2.2.0: before `lite` leaves anything out
            if lite:
                metrics = item.get("metrics")
                if isinstance(metrics, dict):
                    packets = metrics.get("pid_packets") or {}
                    item["metrics"] = {k: v for k, v in metrics.items() if k not in self.LITE_METRICS}
                    item["metrics"]["pid_active"] = sum(1 for count in packets.values() if count)
                for key in self.LITE_STATE:
                    item.pop(key, None)
        return {
            "streams": streams,
            "retention_days": self.store.retention_days,
            "server_time": now,
            "telemetry_window_s": telemetry.window_s,
            "error_window_s": self.ERROR_WINDOW_S,
            "lite": lite,
        }

    def validate_stream(self, data: dict[str, Any]) -> StreamConfig:
        known = {f for f in StreamConfig.__dataclass_fields__}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(f"unknown input setting(s): {', '.join(unknown)}")
        existing = next(
            (
                item
                for item in self.settings.get("streams", [])
                if item["id"] == data.get("id")
            ),
            {},
        )
        config = StreamConfig(
            **{**existing, **data}
        )  # fields the client leaves out keep their saved values
        if not config.id.replace("-", "").replace("_", "").isalnum():
            raise ValueError("stream id may contain letters, numbers, '-' and '_'")
        if not config.name.strip() or not config.url.strip():
            raise ValueError("name and URL are required")
        scheme = urlparse(config.url).scheme.lower()
        if scheme not in {"udp", "rtp", *LINK_SCHEMES}:
            raise ValueError("URL scheme must be udp://, rtp://, srt:// or rist://")
        if scheme in LINK_SCHEMES:
            config = link_settings(config)
        elif config.link_mode != "caller" or config.passphrase or config.encryption_bits or config.rist_buffer_ms:
            raise ValueError("connection mode, encryption and RIST buffer apply only to SRT and RIST inputs")
        parsed = urlparse(config.url)
        try:
            port = parsed.port
        except ValueError:
            port = None
        if not port or not 1 <= port <= 65535:
            raise ValueError("input URL requires a valid port")
        if parsed.hostname:
            if config.link_mode == "listener":
                try:
                    socket.inet_pton(socket.AF_INET6 if ":" in parsed.hostname else socket.AF_INET, parsed.hostname)
                except OSError as exc:
                    raise ValueError("a listener URL may only contain a local IP address to bind to, or none "
                                     "(e.g. srt://:9000 or rist://0.0.0.0:8000)") from exc
        elif config.link_mode != "listener":
            raise ValueError("input URL requires a host (a listener may leave it empty)")
        for key in ("enabled", "pcr_accuracy_alarm"):
            if key in data and type(data[key]) is not bool:
                raise ValueError(f"{key} must be true or false")
        for key in ("bitrate_tolerance_percent", "df_limit_ms", "pcr_jitter_limit_ms"):
            if key in data and not 0 < float(data[key]) <= (
                100 if key == "bitrate_tolerance_percent" else 1e9
            ):
                raise ValueError(f"{key} is outside the allowed positive range")
        if (
            "expected_bitrate_bps" in data
            and config.expected_bitrate_bps
            and config.expected_bitrate_bps < 100_000
        ):
            raise ValueError(
                "expected bitrate is in bit/s: values below 100 kb/s are almost certainly a unit mistake "
                "(enter 0 to disable the bitrate alarm)"
            )
        if "pcr_repetition_limit_ms" in data and (
            type(data["pcr_repetition_limit_ms"]) not in (int, float)
            or data["pcr_repetition_limit_ms"] not in PCR_REPETITION_LIMITS_MS
        ):
            raise ValueError(
                "PCR repetition limit must be 40 ms (also report 40 to 100 ms) or 100 ms (TR 101 290)"
            )
        if "pcr_repetition_limit_ms" in data:
            config.pcr_repetition_limit_ms = float(config.pcr_repetition_limit_ms)
        if "psi_profile" in data and data["psi_profile"] not in PSI_PROFILES:
            raise ValueError("PSI profile must be 'atsc' (SDT optional) or 'dvb' (SDT required)")
        if "capture_seconds" in data and not 10 <= config.capture_seconds <= 600:
            raise ValueError("rolling capture must be between 10 and 600 seconds")
        if "srt_latency_ms" in data:
            if type(config.srt_latency_ms) is not int or not (
                config.srt_latency_ms == 0 or 20 <= config.srt_latency_ms <= 60000
            ):
                raise ValueError(
                    "SRT latency must be 0 (SRT default, 120 ms) or a whole number from 20 to 60000 ms"
                )
        return config

    def save_stream(self, data: dict[str, Any]) -> dict[str, Any]:
        config = self.validate_stream(data)
        with self.lock:
            streams = self.settings.setdefault("streams", [])
            position = next(
                (i for i, item in enumerate(streams) if item["id"] == config.id),
                len(streams),
            )
            streams[position : position + 1] = [
                asdict(config)
            ]  # keep the card order when editing
            self._write_config()
            old = self.workers.pop(config.id, None)
            if old:
                old.stop()
                old.join(timeout=15)
            if config.enabled:
                self._start_worker(config)
        return (
            self.workers[config.id].state()
            if config.enabled
            else {**public_config(asdict(config)), "status": "disabled"}
        )

    def import_streams(
        self,
        rows: list[dict[str, Any]],
        apply: bool = False,
        revision: str | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            current = self.settings.get("streams", [])
            signature = hashlib.sha256(
                json.dumps(current, sort_keys=True).encode()
            ).hexdigest()
            if apply and signature != revision:
                raise ValueError(
                    "input settings changed; preview the spreadsheet again"
                )
            existing = {item["id"]: item for item in current}
            seen, changes, errors = set(), [], []
            for number, row in enumerate(rows, 2):
                try:
                    previous = existing.get(row.get("id"), {})
                    changed = {
                        key: value
                        for key, value in row.items()
                        if key == "id" or key not in previous or value != previous[key]
                    }
                    config = self.validate_stream(changed)
                    if config.id in seen:
                        raise ValueError(f"duplicate ID {config.id}")
                    seen.add(config.id)
                    previous = existing.get(config.id)
                    action = (
                        "add"
                        if previous is None
                        else (
                            "unchanged"
                            if asdict(config) == asdict(StreamConfig(**previous))
                            else "update"
                        )
                    )
                    worker = self.workers.get(config.id)
                    if (
                        action == "update"
                        and worker
                        and (worker.recording or worker.trigger)
                    ):
                        raise ValueError(
                            "stop the recording or disarm the trigger before updating this input"
                        )
                    changes.append(
                        {"row": number, "action": action, "config": asdict(config)}
                    )
                except (TypeError, ValueError, AttributeError) as exc:
                    errors.append({"row": number, "message": str(exc)})
            result = {
                "revision": signature,
                "changes": [{**item, "config": public_config(item["config"])} for item in changes],
                "errors": errors,
                "applied": False,
            }
            if not apply or errors:
                return result
            updated = {
                **existing,
                **{item["config"]["id"]: item["config"] for item in changes},
            }
            self.settings["streams"] = list(updated.values())
            try:
                self._write_config()
            except Exception:
                self.settings["streams"] = current
                raise
            for item in changes:
                if item["action"] == "unchanged":
                    continue
                config = StreamConfig(**item["config"])
                old = self.workers.pop(config.id, None)
                if old:
                    old.stop()
                    old.join(timeout=15)
                if config.enabled:
                    self._start_worker(config)
            result["applied"] = True
            return result

    def health(self, range_s: float = 900) -> dict[str, Any]:
        streams = self.streams()
        now = time.time()
        telemetry = self.health_sampler.telemetry
        enabled = [item for item in streams if item.get("enabled", True)]
        live = [
            item
            for item in enabled
            if item.get("status") == "running"
            and now - (item.get("last_packet_at") or 0) < 3
        ]
        from .reporting.periods import server_zone

        return {
            **self.health_sampler.report(range_s),
            # cycle 23 U4a: zone of the capture file names and e-mail times (the process zone), for the UI's "Server" display zone
            "server_time_zone": server_zone(),
            "receivers": [
                {
                    "id": item["id"],
                    "status": item["status"],
                    "pid": item.get("receiver_pid"),
                    "cpu_percent": item.get("receiver_cpu_percent"),
                    "rss_bytes": item.get("receiver_rss_bytes"),
                    "lag_ms": (item.get("metrics") or {}).get("receiver_lag_ms"),
                    "sample_interval_s": (item.get("metrics") or {}).get(
                        "sample_interval_s"
                    ),
                    "socket_drops": item.get("socket_drops_total", 0),
                    "restarts": item.get("receiver_restarts", 0),
                    "telemetry_drops": item.get("telemetry_drops", 0),
                    "telemetry_drops_recent": telemetry.recent(item["id"], now),
                    "telemetry_drops_last_at": telemetry.last_at(item["id"]),
                    "telemetry_error": item.get("telemetry_error", ""),
                    "snapshot_age_s": item.get("snapshot_age_s"),
                }
                for item in streams
                if item.get("enabled", True)
            ],
            "telemetry_window_s": telemetry.window_s,
            "inputs": {
                "configured": len(streams),
                "enabled": len(enabled),
                "live": len(live),
                "recording": sum(bool(item.get("recording")) for item in streams),
                "armed": sum(bool(item.get("trigger")) for item in streams),
                "bitrate_bps": sum(
                    (item.get("metrics") or {}).get("bitrate_bps", 0)
                    for item in streams
                ),
                "socket_drops_total": sum(
                    item.get("socket_drops_total", 0) for item in streams
                ),
                "socket_drops_recent": sum(
                    (item.get("metrics") or {}).get("socket_drops", 0)
                    for item in streams
                ),
                "reconnects": sum(item.get("reconnects", 0) for item in streams),
                "running_analyses": len(self.progress),
            },
        }

    def set_enabled(self, stream_id: str, enabled: bool) -> dict[str, Any]:
        item = next(
            (
                item
                for item in self.settings.get("streams", [])
                if item["id"] == stream_id
            ),
            None,
        )
        if item is None:
            raise ValueError("unknown input")
        return self.save_stream({"id": stream_id, "enabled": bool(enabled)})

    def delete_stream(self, stream_id: str) -> bool:
        with self.lock:
            before = len(self.settings.get("streams", []))
            self.settings["streams"] = [
                item
                for item in self.settings.get("streams", [])
                if item["id"] != stream_id
            ]
            worker = self.workers.pop(stream_id, None)
            if worker:
                worker.stop()
                worker.join(timeout=15)
            self._write_config()
            return len(self.settings["streams"]) != before

    def capture(self, stream_id: str) -> Path:
        if stream_id not in self.workers:
            raise ValueError("stream is not running")
        return self.workers[stream_id].capture()

    def start_recording(
        self,
        stream_id: str,
        duration_s: float | None,
        include_buffer: bool,
        analyze: bool,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if stream_id not in self.workers:
            raise ValueError("stream is not running")
        details = clean_capture_meta(meta or {})
        result = self.workers[stream_id].start_recording(
            duration_s, include_buffer, analyze
        )
        self.store.set_capture_meta(
            str(Path(result["path"]).resolve()),
            **details,
            source=f"Live recording of input {self._input_label(stream_id)}",
        )
        return result

    def capture_buffer(self, stream_id: str, meta: dict[str, Any] | None = None) -> Path:
        details = clean_capture_meta(meta or {})
        path = self.capture(stream_id)
        self.store.set_capture_meta(
            str(path.resolve()),
            **details,
            source=f"Rolling buffer snapshot of input {self._input_label(stream_id)}",
        )
        return path

    def _input_label(self, stream_id: str) -> str:
        config = next(
            (s for s in self.settings.get("streams", []) if s["id"] == stream_id), {}
        )
        name = config.get("name") or stream_id
        return f"{name} ({stream_id})" if name != stream_id else stream_id

    def set_capture_meta(
        self, path: str | Path, data: dict[str, Any], source: str | None = None
    ) -> dict[str, Any]:
        file_path = self.resolve_media(path)
        return self.store.set_capture_meta(
            str(file_path), **clean_capture_meta(data), source=source
        )

    def stop_recording(self, stream_id: str) -> dict[str, Any]:
        if stream_id not in self.workers:
            raise ValueError("stream is not running")
        return self.workers[stream_id].stop_recording()

    def arm_trigger(self, stream_id: str, spec: dict[str, Any]) -> dict[str, Any]:
        if stream_id not in self.workers:
            raise ValueError("stream is not running")
        worker = self.workers[stream_id]
        worker.trigger_meta = {
            **clean_capture_meta(spec.get("meta") or {}),
            "input": self._input_label(stream_id),
        }
        return worker.arm_trigger(
            {k: v for k, v in spec.items() if k != "meta"}
        )

    def disarm_trigger(self, stream_id: str) -> dict[str, Any] | None:
        if stream_id not in self.workers:
            raise ValueError("stream is not running")
        return self.workers[stream_id].disarm_trigger()

    # ------------------------------------------------------------ cycle 30: capture groups
    # Member functions (group_member_*) are transport independent: the monolith coordinator below calls them in process, the
    # cluster's ProbeManager binds them unchanged behind NATS. The planner is streamscope.capturegroup (pure).
    def capture_capabilities(self) -> dict[str, Any]:
        return capturegroup.capabilities(self.settings)

    def _group_inputs(self) -> list[dict[str, Any]]:
        rows = []
        for item in self.settings.get("streams", []):
            worker = self.workers.get(item["id"])
            state = worker.state() if worker else {}
            rows.append({
                "id": item["id"],
                "name": item.get("name") or item["id"],
                "enabled": bool(item.get("enabled", True)) and worker is not None,
                "status": state.get("status") if worker else "disabled",
                "capture_seconds": int(item.get("capture_seconds", 60)),
                "bitrate_bps": (state.get("metrics") or {}).get("bitrate_bps") or 0,
                "recording": state.get("recording"),
                "trigger": state.get("trigger"),
            })
        return rows

    def _group_plan(self, data: dict[str, Any], mode: str) -> dict[str, Any]:
        meta = clean_capture_meta(data.get("meta") or {})
        self.capture_dir.mkdir(parents=True, exist_ok=True)
        inputs = self._group_inputs()
        in_use = sum(float(i["bitrate_bps"] or 0) for i in inputs if i["recording"])
        return capturegroup.plan(
            data, inputs, self.settings, time.time(), mode=mode, meta=meta,
            free_bytes=shutil.disk_usage(self.capture_dir).free, write_bps_in_use=in_use,
        )

    def _group_fan_out(self, planned: dict[str, Any], call) -> list[dict[str, Any]]:
        """call(member) on every member in parallel; each reply is {index, ok, result} or {index, ok: False, error}."""
        replies: dict[int, dict[str, Any]] = {}

        def run(member: dict[str, Any]) -> None:
            try:
                replies[member["index"]] = {"index": member["index"], "ok": True, "result": call(member)}
            except (ValueError, OSError, RuntimeError) as exc:
                replies[member["index"]] = {"index": member["index"], "ok": False, "error": str(exc)}

        threads = [threading.Thread(target=run, args=(m,), daemon=True) for m in planned["members"]]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return [replies[m["index"]] for m in planned["members"]]

    def _register_group(self, planned: dict[str, Any]) -> dict[str, Any]:
        group, now = planned["group"], time.time()
        entry = {
            "id": group["id"], "mode": group["mode"], "on_member_stop": group["on_member_stop"], "watch": group["watch"],
            "rearm": group["rearm"], "started": now, "fires": 0,
            "members": {
                m["stream_id"]: {"index": m["index"], "label": m["label"], "input": m["input_name"], "role": m["role"],
                                 "ended": None, "seen": now, "windows": 0}
                for m in planned["members"]
            },
        }
        with self.lock:
            self.groups[group["id"]] = entry
        return entry

    def _worker_for(self, stream_id: str) -> ProcessWorker:
        worker = self.workers.get(stream_id)
        if not worker:
            raise ValueError("input is not running")
        return worker

    def _write_origin(self, path: str | Path, origin: dict[str, Any]) -> None:
        self.store.update_media_meta(str(Path(path).resolve()), {"origin": origin})

    def group_member_start(self, stream_id: str, spec: dict[str, Any]) -> dict[str, Any]:
        """Start one member recording (planner spec); returns the worker's recording state."""
        worker = self._worker_for(stream_id)
        result = worker.start_recording(
            spec["duration_s"], spec["include_buffer"], spec["analyze"], pre_s=spec.get("pre_s"),
            start_at=spec["start_at"], name_suffix=spec["name_suffix"], group=spec["group"],
        )
        details = clean_capture_meta(spec.get("meta") or {})
        self.store.set_capture_meta(str(Path(result["path"]).resolve()), **details, source=spec["source"])
        group = result.get("group") or spec["group"]
        self._write_origin(result["path"], capturegroup.build_origin(
            group, result["name"], stream_id,
            {"t0": group.get("t0"), "cmd_latency_ms": result.get("cmd_latency_ms")},
        ))
        return result

    def group_member_stop(self, stream_id: str, stop_at: float | None = None, reason: str | None = None,
                          delete: bool = False) -> dict[str, Any]:
        worker = self._worker_for(stream_id)
        kwargs = {k: v for k, v in (("stop_at", stop_at), ("reason", reason)) if v is not None}
        result = worker.stop_recording(**kwargs)
        if delete and result.get("path"):
            try:
                self.delete_capture(result["path"])
            except (ValueError, OSError):
                pass
        return result

    def group_member_buffer(self, stream_id: str, spec: dict[str, Any]) -> dict[str, Any]:
        worker = self._worker_for(stream_id)
        path = worker.capture(since=spec["since"], until=spec["until"], name_suffix=spec["name_suffix"])
        details = clean_capture_meta(spec.get("meta") or {})
        self.store.set_capture_meta(str(path.resolve()), **details, source=spec["source"])
        group = {**spec["group"], "t0": spec["until"]}
        self._write_origin(path, capturegroup.build_origin(
            group, path.name, stream_id, {"t0": spec["until"], "t_end": spec["until"], "end_reason": "snapshot"},
        ))
        return {"path": str(path), "name": path.name}

    def group_member_arm(self, stream_id: str, spec: dict[str, Any]) -> dict[str, Any] | None:
        worker = self._worker_for(stream_id)
        worker.trigger_meta = {**clean_capture_meta(spec.get("meta") or {}), "input": spec["source_tail"]}
        return worker.arm_trigger({**spec["trigger"], "group": spec["group"]})

    def group_member_disarm(self, stream_id: str, group_id: str | None = None) -> dict[str, Any] | None:
        worker = self._worker_for(stream_id)
        armed = capturegroup.group_of(worker.trigger)
        if group_id and (not armed or armed["id"] != group_id):
            return worker.trigger
        return worker.disarm_trigger()

    def group_member_fire(self, stream_id: str, info: dict[str, Any]) -> dict[str, Any] | None:
        """A sibling fired: info = {t, reason, pre_s, post_s, rearm, group_id}."""
        return self._worker_for(stream_id).group_fire(
            info["t"], info["reason"], info["pre_s"], info["post_s"], bool(info.get("rearm")), info.get("group_id"),
        )

    def start_capture_group(self, data: dict[str, Any]) -> dict[str, Any]:
        planned = self._group_plan(data, "record" if data.get("duration_s") else "manual")
        gid = planned["group"]["id"]
        self._register_group(planned)
        replies = self._group_fan_out(
            planned, lambda m: self.group_member_start(m["stream_id"], m["spec"])
        )
        undo = capturegroup.rollback_needed(replies)
        if undo or not all(r["ok"] for r in replies):
            for index in undo:
                member = planned["members"][index]
                try:
                    self.group_member_stop(member["stream_id"], delete=True)
                except (ValueError, OSError):
                    pass
            self.groups.pop(gid, None)
            raise capturegroup.GroupError(capturegroup.start_failure(planned, replies))
        rows = [
            {
                "index": r["index"], "ok": True, "name": r["result"].get("name"), "state": "recording",
                "cmd_latency_ms": r["result"].get("cmd_latency_ms"), "clock_offset_ms": 0.0,
            }
            for r in replies
        ]
        main = {k: v for k, v in replies[0]["result"].items() if k != "group"}
        return {**main, "group": capturegroup.group_response(planned, rows, "recording")}

    def capture_group_buffer(self, data: dict[str, Any]) -> dict[str, Any]:
        planned = self._group_plan(data, "buffer")
        replies = self._group_fan_out(planned, lambda m: self.group_member_buffer(m["stream_id"], m["spec"]))
        if not all(r["ok"] for r in replies):
            for reply in replies:
                if reply["ok"]:
                    try:
                        self.delete_capture(reply["result"]["path"])
                    except (ValueError, OSError):
                        pass
            raise capturegroup.GroupError(capturegroup.start_failure(planned, replies))
        analyze = planned["group"]["analyze"]
        rows = []
        for reply in replies:
            path = reply["result"]["path"]
            rows.append({"index": reply["index"], "ok": True, "name": reply["result"]["name"], "path": path,
                         "state": "saved", "analysis_id": self.analyze_async(path) if analyze else None})
        block = capturegroup.group_response(planned, rows, "saved")
        return {"path": rows[0]["path"], "analysis_id": rows[0]["analysis_id"], "group": block}

    def arm_group_trigger(self, data: dict[str, Any]) -> dict[str, Any]:
        planned = self._group_plan(data, "trigger")
        gid = planned["group"]["id"]
        self._register_group(planned)
        replies = self._group_fan_out(planned, lambda m: self.group_member_arm(m["stream_id"], m["spec"]))
        if not all(r["ok"] for r in replies):
            for reply in replies:
                if reply["ok"]:
                    try:
                        self.group_member_disarm(planned["members"][reply["index"]]["stream_id"], gid)
                    except ValueError:
                        pass
            self.groups.pop(gid, None)
            raise capturegroup.GroupError(capturegroup.start_failure(planned, replies))
        rows = [{"index": r["index"], "ok": True, "state": "armed"} for r in replies]
        main = {k: v for k, v in (replies[0]["result"] or {}).items() if k != "group"}
        return {**main, "group": capturegroup.group_response(planned, rows, "armed")}

    def stop_capture_group(self, group_id: str) -> dict[str, Any]:
        with self.lock:
            entry = self.groups.get(group_id)
        if not entry:
            raise capturegroup.NoSuchGroup(group_id)
        t1 = capturegroup.stop_plan(time.time(), capturegroup.stop_margin(self.settings))
        members = sorted(entry["members"].items(), key=lambda kv: kv[1]["index"])
        results: dict[str, dict[str, Any]] = {}

        def stop(stream_id: str) -> None:
            try:
                results[stream_id] = {
                    "ok": True, "info": self.group_member_stop(stream_id, stop_at=t1, reason="stopped manually")}
            except (ValueError, OSError) as exc:
                results[stream_id] = {"ok": False, "error": str(exc)}

        threads = [threading.Thread(target=stop, args=(sid,), daemon=True) for sid, _ in members]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        if not any(r["ok"] for r in results.values()):
            raise ValueError("no recording is running in this group")
        if entry["mode"] != "trigger":
            # Forget the group now: the worker's "ended" event can arrive after this reply, and until then a second stop
            # would find the group and answer 400 instead of 404.
            for sid, member in members:
                if results[sid]["ok"]:
                    member["ended"] = member["ended"] or "stopped manually"
            self._drop_finished_group(entry)
        rows = []
        for sid, member in members:
            outcome = results[sid]
            info = outcome.get("info") or {}
            rows.append({
                "index": member["index"], "stream_id": sid, "label": member["label"], "name": info.get("name"),
                "bytes": info.get("bytes"), "reason": info.get("reason") or outcome.get("error"),
                "analysis_id": info.get("analysis_id"), "state": "stopped" if outcome["ok"] else "not recording",
            })
        main = {k: v for k, v in (results[members[0][0]].get("info") or {}).items() if k not in ("group", "measured")}
        return {**main, "group": capturegroup.stop_response({"id": group_id}, rows)}

    def disarm_group_trigger(self, group_id: str) -> dict[str, Any]:
        with self.lock:
            entry = self.groups.get(group_id)
        if not entry or entry["mode"] != "trigger":
            raise capturegroup.NoSuchGroup(group_id)
        rows = []
        for sid, member in sorted(entry["members"].items(), key=lambda kv: kv[1]["index"]):
            try:
                self.group_member_disarm(sid, group_id)
                state = "disarmed"
            except ValueError as exc:
                state = f"unreachable: {exc}"
            worker = self.workers.get(sid)
            if not (worker and capturegroup.group_of(worker.recording)):
                member["ended"] = member["ended"] or "disarmed"
            rows.append({"index": member["index"], "stream_id": sid, "label": member["label"], "state": state})
        self._drop_finished_group(entry)
        return {"trigger": None, "group": {"id": group_id, "members": rows}}

    def _drop_finished_group(self, entry: dict[str, Any]) -> None:
        if all(m["ended"] for m in entry["members"].values()):
            with self.lock:
                self.groups.pop(entry["id"], None)

    # coordinator events (called on the ProcessWorker supervisor thread: never block it)
    def _group_event(self, stream_id: str, kind: str, info: dict[str, Any]) -> None:
        entry = self.groups.get((info.get("group") or {}).get("id"))
        member = entry["members"].get(stream_id) if entry else None
        if not member:
            return
        if kind == "group_heartbeat":
            member["seen"] = time.time()
        elif kind == "group_fired":
            threading.Thread(target=self._group_fan_fire, args=(entry, stream_id, info), daemon=True).start()
        elif kind == "group_ended":
            self._group_member_ended(entry, stream_id, info.get("reason") or "", bool(info.get("early")))

    def _group_fan_fire(self, entry: dict[str, Any], origin: str, info: dict[str, Any]) -> None:
        entry["fires"] += 1
        if entry["watch"] == "main" and entry["members"][origin]["index"] != 0:
            return
        fire = {"t": info["t"], "reason": info["reason"], "pre_s": info["pre_s"], "post_s": info["post_s"],
                "rearm": info.get("rearm"), "group_id": entry["id"]}

        def one(stream_id: str) -> None:
            try:
                self.group_member_fire(stream_id, fire)
            except ValueError:
                pass

        threads = [threading.Thread(target=one, args=(sid,), daemon=True)
                   for sid, m in entry["members"].items() if sid != origin and not m["ended"]]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def _group_member_ended(self, entry: dict[str, Any], stream_id: str, reason: str, early: bool) -> None:
        member = entry["members"][stream_id]
        if member["ended"]:
            return
        if entry["mode"] == "trigger" and entry["rearm"]:
            member["windows"] += 1  # the trigger stays armed: this was one window
            ended = False
        else:
            member["ended"] = reason or "ended"
            ended = True
        if early and entry["on_member_stop"] == "stop_all":
            threading.Thread(target=self._group_cascade, args=(entry, stream_id, reason), daemon=True).start()
        if ended and entry["mode"] == "trigger" and member["index"] == 0 and entry["watch"] == "main":
            threading.Thread(target=self._group_disarm_rest, args=(entry,), daemon=True).start()
        self._drop_finished_group(entry)

    def _group_cascade(self, entry: dict[str, Any], origin: str, reason: str) -> None:
        member = entry["members"][origin]
        text = capturegroup.cascade_reason(member["label"] or member["input"], reason)
        t1 = capturegroup.stop_plan(time.time(), capturegroup.stop_margin(self.settings))
        for sid, other in list(entry["members"].items()):
            if sid != origin and not other["ended"]:
                try:
                    self.group_member_stop(sid, stop_at=t1, reason=text)
                except (ValueError, OSError):
                    pass

    def _group_disarm_rest(self, entry: dict[str, Any]) -> None:
        for sid, member in list(entry["members"].items()):
            if member["index"] != 0 and not member["ended"]:
                try:
                    self.group_member_disarm(sid, entry["id"])
                except ValueError:
                    pass
                worker = self.workers.get(sid)
                if not (worker and capturegroup.group_of(worker.recording)):
                    member["ended"] = "disarmed"
        self._drop_finished_group(entry)

    def supervise_groups(self, now: float | None = None) -> None:
        """Liveness (3.4): a member whose worker no longer shows the group's recording or trigger has ended early."""
        now = now if now is not None else time.time()
        for entry in list(self.groups.values()):
            gid = entry["id"]
            for sid, member in list(entry["members"].items()):
                if member["ended"]:
                    continue
                worker = self.workers.get(sid)
                state = worker.state() if worker else {}
                recording = capturegroup.group_of(state.get("recording"))
                trigger = capturegroup.group_of(state.get("trigger"))
                if (recording and recording["id"] == gid) or (trigger and trigger["id"] == gid):
                    member["seen"] = now
                    continue
                last = state.get("last_recording")
                last_group = capturegroup.group_of(last)
                if last_group and last_group["id"] == gid:  # the group_ended event was lost
                    reason = last.get("reason") or "ended"
                    self._group_member_ended(entry, sid, reason, capturegroup.is_early_end(reason))
                elif now - entry["started"] > 3 and now - member["seen"] > 3:
                    reason = "receiver restarted" if worker else "input disabled"
                    self._group_member_ended(entry, sid, reason, True)

    def _group_loop(self) -> None:
        while not self._idle_stop.wait(1.0):
            try:
                self.supervise_groups()
            except Exception:
                pass

    def bitrate_history(self, stream_id: str, seconds: int, since: float | None = None,
                        until: float | None = None) -> dict[str, Any]:
        worker = self.workers.get(stream_id)
        now = time.time()
        until = until if until is not None else now
        since = since if since is not None else until - seconds
        resolution = max(60, int((until - since) / 900 / 60 + 0.999) * 60)
        if worker and since >= now - HISTORY_SECONDS:
            live = worker.bitrate_history(min(HISTORY_SECONDS, int(now - since) + 2))
            samples = [s for s in live["samples"] if since <= s["t"] <= until]
            # In-memory history restarts with the receiver; fill the earlier part from stored 1 s totals.
            start = samples[0]["t"] if samples else until
            stored = [
                {"t": row["t"], "ts": round(row["avg"]), "pids": {}, "stored": True}
                for row in self.store.bitrate_series(stream_id, since, min(start - 0.5, until), 1)
            ] if start - since > 2 else []
            live.update({"samples": stored + samples, "since": since, "until": until,
                         "stored_samples": len(stored)})
            return live
        rows = self.store.pid_rows(stream_id, since, until, resolution)
        samples: dict[float, dict[str, Any]] = {}
        for row in rows:
            item = samples.setdefault(row["ts"], {"t": row["ts"], "ts": 0, "pids": {}})
            item["pids"][row["pid"]] = round(row["bitrate"])
        # TS total comes from the 1 s table so a short outage still shows as the bucket minimum.
        for row in self.store.bitrate_series(stream_id, since, until, resolution):
            item = samples.setdefault(row["t"], {"t": row["t"], "pids": {}, "stored": True})
            item.update(ts=round(row["avg"]), ts_min=round(row["min"]), ts_max=round(row["max"]))
        for item in samples.values():
            item.setdefault("ts", sum(item["pids"].values()))
        result = condense_pids(
            sorted(samples.values(), key=lambda s: s["t"]),
            worker.pid_names() if worker else {},
            resolution,
        )
        result.update({"since": since, "until": until})
        return result

    def bitrate_columns(self, stream_id: str, since: float, until: float, step: float | None = None) -> dict[str, Any]:
        """`/bitrates?format=columns` (history.py). The receiver's 1 s memory serves the last hour, stored minutes the rest."""
        worker = self.workers.get(stream_id)
        live = (lambda seconds, _step: worker.bitrate_history(seconds)) if worker else None
        return history.bitrate_columns(self.store, stream_id, since, until, step, live,
                                       worker.pid_names() if worker else {}, time.time())

    def thumbnail(self, stream_id: str) -> tuple[dict[str, Any], bytes | None]:
        worker = self.workers.get(stream_id)
        if not worker:
            return {"eligible": False, "reason": "Input is disabled"}, None
        return worker.request_thumbnail(), worker.thumbnail()

    def _worker(self, stream_id: str) -> ProcessWorker:
        worker = self.workers.get(stream_id)
        if not worker:
            raise ValueError("input is not running")
        return worker

    def pid_stats(self, stream_id: str, seconds: int) -> dict[str, Any]:
        return self._worker(stream_id).pid_stats(seconds)

    def srt_report(self, stream_id: str, since: float | None = None,
                   until: float | None = None) -> dict[str, Any]:
        report = self._worker(stream_id).srt_report()
        until = until if until is not None else time.time()
        since = since if since is not None else until - 900
        bucket = max(60, int((until - since) / 900 / 60 + 0.999) * 60)
        rows = self.store.srt_history(stream_id, since, until, bucket)
        totals = {key: sum(row[key] for row in rows) for key in (
            "packetsUnique", "packetsLost", "packetsDropped", "packetsRetransmitted", "packetsBelated")}
        received = totals["packetsUnique"] + totals["packetsLost"]
        rtts = [row for row in rows if row["rtt_ms"] is not None]
        rtt_samples = sum(row["rtt_samples"] for row in rtts)
        rtt = {"min": min((row["rtt_min_ms"] for row in rtts), default=None),
               "avg": sum(row["rtt_ms"] * row["rtt_samples"] for row in rtts) / rtt_samples if rtt_samples else None,
               "max": max((row["rtt_max_ms"] for row in rtts), default=None)}
        report.update({"history": rows, "since": since, "until": until, "resolution_s": bucket,
                   "window": {**totals, "rtt_ms": rtt, "loss_percent": totals["packetsLost"] * 100 / received if received else 0}})
        return report

    def delete_stream_history(
        self, stream_id: str, reset_counters: bool = False
    ) -> dict[str, Any]:
        if not any(
            item["id"] == stream_id for item in self.settings.get("streams", [])
        ):
            raise ValueError("unknown input")
        result = self.store.delete_stream_history(stream_id)
        worker = self.workers.get(stream_id)
        if worker:
            worker.clear_history()
            if reset_counters:
                self.save_stream(
                    {"id": stream_id}
                )  # restarts the input: live counters and buffers start again
        result["counters_reset"] = bool(worker and reset_counters)
        return result

    MEDIA_EXTENSIONS = (".ts", ".mpg", ".mpeg", ".m2ts", ".mts", ".trp")

    def resolve_media(self, path: str | Path) -> Path:
        file_path = Path(path).expanduser().resolve()
        if not any(file_path.is_relative_to(root) for root in self.media_roots):
            # Picture-quality references, outputs and the inbox (cycle 20 W9; comparisons may use inbox files) are
            # readable by the frame viewer, any video container.
            from .pq_jobs import VIDEO_EXTENSIONS
            pq_dir = Path(self.settings.get("pq_dir") or Path(self.settings["database"]).parent / "pq")
            pq_roots = [(pq_dir / folder).resolve() for folder in ("references", "outputs", "inbox")]
            if not (any(file_path.is_relative_to(root) for root in pq_roots)
                    and (file_path.suffix.lower() in VIDEO_EXTENSIONS or is_mpegts(file_path))
                    and not file_path.is_relative_to(self.cache_dir.resolve())):
                raise ValueError("path is outside the configured media directories")
        if not file_path.is_file():
            raise ValueError("file does not exist")
        return file_path

    def list_media(self, limit: int = 2000) -> list[dict[str, Any]]:
        result = []
        meta = self.store.capture_meta()
        for root in self.media_roots:
            if not root.is_dir():
                continue
            for path in root.rglob("*"):
                if (
                    path.suffix.lower() in self.MEDIA_EXTENSIONS
                    and path.is_file()
                    and not path.is_relative_to(self.cache_dir.resolve())
                ):
                    stat = path.stat()
                    result.append(
                        {
                            "path": str(path),
                            "name": path.name,
                            "size": stat.st_size,
                            "mtime": stat.st_mtime,
                            "root": str(root),
                            "pcap_available": any(
                                path.with_suffix(suffix).is_file()
                                for suffix in (".pcap", ".pcapng")
                            ),
                            "meta": meta.get(str(path.resolve())),
                            "deletable": not path.is_symlink()
                            and path.resolve().parent == self.capture_dir.resolve(),
                        }
                    )
                    if len(result) >= limit:
                        return result
        return sorted(result, key=lambda item: item["mtime"], reverse=True)

    def capture_download(self, path: str, format: str) -> Path:
        source = self.resolve_media(path)
        if source.suffix.lower() not in self.MEDIA_EXTENSIONS:
            raise ValueError("select a capture file")
        if format == "ts":
            return source
        if format == "pcap":
            for suffix in (".pcap", ".pcapng"):
                candidate = source.with_suffix(suffix)
                if candidate.is_file():
                    return self.resolve_media(candidate)
            raise ValueError(
                "No original PCAP was recorded for this capture. TS files do not retain IP/UDP/RTP headers or wire timestamps."
            )
        raise ValueError("download format must be ts or pcap")

    def delete_capture(self, path: str | Path) -> dict[str, Any]:
        requested = Path(path).expanduser()
        file_path = requested.resolve()
        if requested.is_symlink() or file_path.parent != self.capture_dir.resolve():
            raise ValueError(
                "only files directly inside the capture directory can be deleted"
            )
        if (
            file_path.suffix.lower() not in self.MEDIA_EXTENSIONS
            or not file_path.is_file()
        ):
            raise ValueError("capture file does not exist or is not a transport stream")
        with self.lock, ExitStack() as locks:
            for worker in self.workers.values():
                locks.enter_context(worker.lock)
                if worker.capture_in_use(str(file_path)):
                    raise ValueError("stop the active recording before deleting it")
            for analysis_id in list(self.progress):
                analysis = self.store.analysis(analysis_id)
                if analysis and Path(analysis["path"]).resolve() == file_path:
                    raise ValueError(
                        "wait for the running analysis to finish before deleting this capture"
                    )
            size = file_path.stat().st_size
            file_path.unlink()
        self.store.delete_capture_meta(str(file_path))
        return {"deleted": True, "path": str(file_path), "bytes": size}

    def audio_levels(
        self, path: str | Path, start: bool = False, force: bool = False
    ) -> dict[str, Any]:
        """Cached per-file audio level analysis, computed in a low-priority child process."""
        file_path = self.resolve_media(path)
        stat = file_path.stat()
        key = hashlib.sha1(
            f"{file_path}|{stat.st_size}|{stat.st_mtime_ns}|audio-v1".encode()
        ).hexdigest()
        cache = self.cache_dir / "audio" / f"{key}.json"
        with self.lock:
            job = self.audio_jobs.get(key)
            if job and job["status"] == "running":
                return dict(job)
            if force:
                cache.unlink(missing_ok=True)
            try:  # read, not check-then-read: the cache cleaner may remove it meanwhile (cycle 24)
                result = json.loads(cache.read_text())
                cachectl.touch(self.cache_dir, f"audio/{key}.json")
                return {"status": "complete", "key": key, "result": result}
            except (OSError, ValueError):
                pass
            if not start:
                return dict(job) if job else {"status": "missing", "key": key}
            job = self.audio_jobs[key] = {
                "status": "running",
                "progress": 0.0,
                "key": key,
            }

        def run() -> None:
            try:
                result = run_job(
                    "audio_levels",
                    {"path": str(file_path)},
                    lambda value: job.update(progress=value),
                    timeout=3600,
                )
                if cachectl.writes_allowed(self.cache_dir, "probe")[0]:
                    cache.parent.mkdir(parents=True, exist_ok=True)
                    temporary = cache.with_name(f".{cache.name}.{os.getpid()}.tmp")
                    temporary.write_text(json.dumps(result))
                    temporary.replace(cache)
                    cachectl.note(self.cache_dir, f"audio/{key}.json", file_path)
                    job.update(status="complete", progress=1.0)
                else:  # emergency: the result is shown once, not kept
                    job.update(status="complete", progress=1.0, result=result)
            except Exception as exc:
                job.update(status="failed", error=str(exc))

        threading.Thread(target=run, name=f"audio-{key[:8]}", daemon=True).start()
        return dict(job)

    def analyze_async(self, path: str | Path) -> int:
        file_path = self.resolve_media(path)
        if not is_mpegts(file_path):
            raise ValueError(NON_TS_ANALYZE_MESSAGE)
        analysis_id = self.store.create_analysis(str(file_path))
        self.progress[analysis_id] = 0.0

        def update(value: float) -> None:
            self.progress[analysis_id] = value

        def run() -> None:
            try:
                result = run_job("analyze", {"path": str(file_path)}, update)
                for event in result["scte35"]:
                    self.store.scte35(f"file:{file_path.name}", event)
                self.store.finish_analysis(analysis_id, result)
            except Exception as exc:
                self.store.finish_analysis(analysis_id, None, str(exc))
            finally:
                self.progress.pop(analysis_id, None)

        threading.Thread(
            target=run, name=f"analysis-{analysis_id}", daemon=True
        ).start()
        return analysis_id

    def _write_config(self) -> None:
        temporary = self.config_path.with_suffix(".tmp")
        try:
            mode = self.config_path.stat().st_mode & 0o660
        except FileNotFoundError:
            mode = 0o640
        # Inputs can hold SRT/RIST passphrases: never leave the file readable by other users.
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(json.dumps(self.settings, indent=2) + "\n")
        temporary.replace(self.config_path)
