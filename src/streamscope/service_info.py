"""`service_info` and `content.differences` of a channel (2.4.0, docs/design/product-implementation-plan.md 4.2).

`service_info` is built from the PMTs plus what only the pictures say: the picture size (the sequence parameters of H.264,
HEVC, VVC and MPEG-2) and whether captions (A/53 cc_data) arrive. Nothing is decoded: only the first bytes of each picture
are kept and searched. A value that was not seen is null.

`content` is `{"v": 1, "differences": [...]}`, without a `state`: that key belongs to the picture and sound checks.
"""
from __future__ import annotations

import time
from typing import Any

from . import expected_content
from .analyzer import HevcScanner, TsAnalyzer, VvcScanner, parse_sps

SCAN_BYTES = 8192           # parameter sets and caption data come before the picture data
CAPTION_WINDOW_S = 30.0     # captions are "missing" after this long without any
GAP_S = 5.0                 # without pictures for this long, nothing is known about captions
CAPTION_CODECS = ("h264", "hevc", "mpeg2")
CODEC_NAMES = {"h264": "H.264", "hevc": "HEVC", "mpeg2": "MPEG-2", "vvc": "VVC", "av1": "AV1", "jpegxs": "JPEG XS",
               "jpeg2000": "JPEG 2000", "ac3": "AC-3", "eac3": "E-AC-3", "ac4": "AC-4", "aac": "AAC", "aac-latm": "AAC",
               "mpeg-audio": "MPEG audio", "mpegh": "MPEG-H"}
_START = b"\x00\x00\x01"


def picture_size(codec: str | None, data: bytes) -> tuple[int, int] | None:
    """(width, height) of the first sequence parameters in `data` (the start of a video PES payload), else None."""
    if codec == "mpeg2":
        at = data.find(_START + b"\xb3")
        if at < 0 or at + 7 > len(data):
            return None
        a, b, c = data[at + 4:at + 7]
        return _checked(f"{(a << 4) | (b >> 4)}x{((b & 0x0F) << 8) | c}")
    if codec not in ("h264", "hevc", "vvc"):
        return None
    at = data.find(_START)
    while 0 <= at < len(data) - 5:
        first, second = data[at + 3], data[at + 4]
        if codec == "h264" and first & 0x9F == 7:
            info = parse_sps(_nal(data, at + 3, 160))
            return _checked(info["resolution"]) if info else None
        if codec == "hevc" and not first & 0x80 and (first >> 1) & 0x3F == 33:
            scanner = HevcScanner()
            scanner._nal(_nal(data, at + 3, 256))
            return _checked(scanner.sps_info.get("resolution"))
        if codec == "vvc" and not first & 0x80 and second >> 3 == 15:
            scanner = VvcScanner()
            scanner._nal(_nal(data, at + 3, 256))
            return _checked(scanner.sps_info.get("resolution"))
        at = data.find(_START, at + 3)
    return None


def _nal(data: bytes, start: int, limit: int) -> bytes:
    end = data.find(_START, start, start + limit)
    return data[start:end if end >= 0 else start + limit]


def _checked(resolution: str | None) -> tuple[int, int] | None:
    width, _, height = (resolution or "").partition("x")
    if width.isdigit() and height.isdigit() and 0 < int(width) <= 32768 and 0 < int(height) <= 32768:
        return int(width), int(height)
    return None


class Pictures:
    """Watches the start of every video PES of one receiver (`TsAnalyzer.pictures`)."""

    def __init__(self, clock=time.monotonic) -> None:
        self.clock = clock
        self.open: dict[int, bytearray] = {}        # PIDs whose current picture is still being collected
        self.seen: dict[int, dict[str, Any]] = {}

    def packet(self, pid: int, codec: str | None, payload: bytes, start: bool) -> None:
        if start:
            if pid in self.open:                    # a picture shorter than SCAN_BYTES
                self._look(pid, codec, self.open.pop(pid))
            if len(payload) >= 9 and payload[:3] == _START:
                self.open[pid] = bytearray(payload[9 + payload[8]:])
            return
        data = self.open[pid]
        data += payload
        if len(data) >= SCAN_BYTES:
            del self.open[pid]
            self._look(pid, codec, data)

    def reset(self) -> None:
        self.open.clear()

    def _look(self, pid: int, codec: str | None, data: bytearray) -> None:
        now = self.clock()
        state = self.seen.get(pid)
        if state is None or state["codec"] != codec:
            state = self.seen[pid] = {"codec": codec, "size": None, "since": now, "last": now, "cc": None}
        elif now - state["last"] > GAP_S:
            state.update(since=now, cc=None)
        state["last"] = now
        data = bytes(data)
        if b"GA94\x03" in data:
            state["cc"] = now
        size = picture_size(codec, data)
        if size:
            state["size"] = size

    def size(self, pid: int, codec: str | None) -> tuple[int | None, int | None]:
        state = self.seen.get(pid)
        return state["size"] if state and state["codec"] == codec and state["size"] else (None, None)

    def captions(self, pid: int) -> bool | None:
        state = self.seen.get(pid)
        if not state or self.clock() - state["last"] > GAP_S:
            return None
        if state["cc"] is not None and self.clock() - state["cc"] < CAPTION_WINDOW_S:
            return True
        if state["codec"] not in CAPTION_CODECS:
            return None
        quiet_since = state["since"] if state["cc"] is None else state["cc"]
        return False if state["last"] - quiet_since >= CAPTION_WINDOW_S else None


def _language(stream: dict[str, Any]) -> str:
    for item in stream.get("descriptors") or []:
        for entry in item.get("languages") or [] if item.get("tag") == 0x0A else []:
            code = "".join(ch for ch in str(entry.get("language") or "").lower() if "a" <= ch <= "z")
            if len(code) == 3:
                return code
    return ""


def _codec_name(stream: dict[str, Any]) -> str:
    if stream.get("stream_type") == 0x01:
        return "MPEG-1"
    return CODEC_NAMES.get(stream.get("codec"), "")


def build(analyzer: TsAnalyzer) -> dict[str, Any] | None:
    """The `service_info` of what `analyzer` receives; None until every PMT the PAT lists has been seen (or with more
    programs than an expected state can hold)."""
    numbers = sorted(set(list(analyzer.pmt_pids.values())))
    pmts = [analyzer.pmts.get(number) for number in numbers]
    if not analyzer.pat or not numbers or len(numbers) > expected_content.MAX_PROGRAMS or not all(pmts):
        return None
    pictures = analyzer.pictures
    programs = []
    for number, pmt in zip(numbers, pmts):
        video, audio, captions, scte35 = [], [], [], False
        for stream in pmt["streams"]:
            pid = stream["pid"]
            if stream["kind"] == "video":
                width, height = pictures.size(pid, stream.get("codec")) if pictures else (None, None)
                video.append({"pid": pid, "codec": _codec_name(stream), "width": width, "height": height})
                captions.append(pictures.captions(pid) if pictures else None)
            elif stream["kind"] == "audio":
                audio.append({"pid": pid, "codec": _codec_name(stream), "language": _language(stream)})
            elif stream["kind"] == "scte35":
                scte35 = True
        has_captions = True if True in captions else False if captions and all(c is False for c in captions) else None
        programs.append({"number": number, "video": video[:expected_content.MAX_TRACKS],
                         "audio": audio[:expected_content.MAX_TRACKS], "captions": has_captions, "scte35": scte35})
    return {"programs": programs}


def _unverified(expected: Any, service_info: Any) -> bool:
    """A saved picture size or caption flag that cannot be compared yet (just after a start, for example)."""
    try:
        wanted, current = expected_content.programs_of(expected), expected_content.programs_of(service_info)
    except ValueError:
        return True
    def known(programs: list[dict[str, Any]]) -> tuple[int, int]:
        return (sum(1 for p in programs for v in p["video"] if v["width"] and v["height"]),
                sum(1 for p in programs if p["captions"] is not None))
    return any(have < want for want, have in zip(known(wanted), known(current)))


def content_of(expected: Any, item: dict[str, Any]) -> dict[str, Any] | None:
    """The `content.differences` of one status item with the saved state `expected`, as `{"v": 1, "differences"}`; None when nothing can be said: no saved state, no
    picture or sound known, or no difference found while a saved value is not known yet (that is not "matches")."""
    info = item.get("service_info")
    if not expected or not isinstance(info, dict) or item.get("status") != "running":
        return None
    if not any(p.get("video") or p.get("audio") for p in info.get("programs") or [] if isinstance(p, dict)):
        return None
    differences = expected_content.compare(expected, info)
    if not differences and _unverified(expected, info):
        return None
    return {"v": 1, "differences": differences}


def attach(item: dict[str, Any], expected: Any) -> None:
    """Set `item["content"]["differences"]` for `expected`, or remove it when nothing can be said. The other keys of
    `content` (the picture and sound checks) stay; differences that somebody else put there do not."""
    found = content_of(expected, item)
    content = item.get("content") if isinstance(item.get("content"), dict) else None
    rest = {key: value for key, value in (content or {}).items() if key != "differences"}
    if found is not None:
        item["content"] = {**found, **rest}
    elif set(rest) - {"v"}:
        item["content"] = rest
    else:
        item.pop("content", None)
