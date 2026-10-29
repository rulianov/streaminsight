"""Caption transport inventory and extraction through CCExtractor/FFmpeg."""
from __future__ import annotations

import json
import shutil
import subprocess
import zipfile
import datetime
from collections import Counter
from pathlib import Path
from typing import Any, Callable

import srt
from defusedxml import ElementTree

from . import media
from .analyzer import TsAnalyzer, iter_ts_packets


class CaptionScanner:
    def __init__(self, escaped: bool = False):
        self.escaped = escaped
        self.counts = Counter()
        self.services = Counter()
        self.sequence = None
        self.packet = bytearray()
        self.expected = 0
        self.blocks = []

    def feed(self, payload: bytes) -> list[bytes]:
        if self.escaped:
            payload = payload.replace(b"\x00\x00\x03", b"\x00\x00")
        position, blocks = 0, []
        while (position := payload.find(b"GA94\x03", position)) >= 0:
            if position + 7 > len(payload):
                self.counts["truncated_blocks"] += 1
                break
            flags = payload[position + 5]
            count = flags & 31
            end = position + 7 + count * 3
            if end >= len(payload):
                self.counts["truncated_blocks"] += 1
                break
            if not flags & 0x40:
                position = end + 1
                continue
            self.counts["a53_blocks"] += 1
            blocks.append(payload[position:end + 1])
            for offset in range(position + 7, end, 3):
                marker, first, second = payload[offset:offset + 3]
                if marker & 0xF8 != 0xF8:
                    self.counts["marker_errors"] += 1
                    continue
                if not marker & 4:
                    self.counts["invalid_or_padding_triplets"] += 1
                    continue
                kind = marker & 3
                if kind < 2:
                    if (first & 127) or (second & 127):
                        self.counts[f"cea608_field{kind + 1}_pairs"] += 1
                        self.counts["parity_errors"] += int(first.bit_count() % 2 != 1) + int(second.bit_count() % 2 != 1)
                else:
                    self.counts["dtvcc_triplets"] += 1
                    if kind == 3:
                        if self.packet and len(self.packet) < self.expected:
                            self.counts["incomplete_dtvcc_packets"] += 1
                        sequence = first >> 6
                        if self.sequence is not None and sequence != (self.sequence + 1) % 4:
                            self.counts["sequence_errors"] += 1
                        self.sequence = sequence
                        self.expected = (first & 63 or 64) * 2 - 1
                        self.packet = bytearray([second])
                    elif self.packet:
                        self.packet.extend((first, second))
                    if self.packet and len(self.packet) >= self.expected:
                        self._services(bytes(self.packet[:self.expected]))
                        self.packet.clear()
            position = end + 1
        return blocks

    def _services(self, packet: bytes):
        position = 0
        while position < len(packet):
            header = packet[position]; position += 1
            service, size = header >> 5, header & 31
            if service == 7:
                if position >= len(packet):
                    self.counts["service_block_errors"] += 1; return
                service = packet[position] & 63; position += 1
            if position + size > len(packet):
                self.counts["service_block_errors"] += 1; return
            if service and size:
                self.services[service] += 1
            position += size

    def report(self):
        compatibility = bool(self.counts["cea608_field1_pairs"] + self.counts["cea608_field2_pairs"])
        counts = dict(self.counts)
        if self.packet: counts["incomplete_dtvcc_packets"] = counts.get("incomplete_dtvcc_packets", 0) + 1
        return {"counts": counts, "cea608_in_a53_container": compatibility,
                "native_cea708": bool(self.services), "cea708_services": dict(self.services),
                "classification": "CEA-608 compatibility + native CEA-708" if compatibility and self.services else
                    "CEA-608 compatibility in A/53 cc_data (608-in-708 transport)" if compatibility else
                    "Native CEA-708" if self.services else "DTVCC transport observed; no complete service block" if self.counts["dtvcc_triplets"] else "No non-padding A/53 caption payload detected"}


def cue_report(text: str) -> dict[str, Any]:
    cues = [{"start": cue.start.total_seconds(), "end": cue.end.total_seconds(), "text": cue.content}
            for cue in srt.parse(text, ignore_errors=False)]
    durations = [cue["end"] - cue["start"] for cue in cues]
    return {"cues": cues[:2000], "cue_count": len(cues), "first_s": cues[0]["start"] if cues else None,
            "last_s": max((cue["end"] for cue in cues), default=None),
            "duration_min_s": min(durations, default=None), "duration_max_s": max(durations, default=None),
            "overlaps": sum(right["start"] < left["end"] for left, right in zip(cues, cues[1:])),
            "invalid_durations": sum(duration <= 0 for duration in durations)}


def webvtt(text: str) -> str:
    return "WEBVTT\n\n" + "\n".join(f"{number}\n{srt.timedelta_to_srt_timestamp(cue.start).replace(',', '.')} --> {srt.timedelta_to_srt_timestamp(cue.end).replace(',', '.')}\n{cue.content}\n"
                                  for number, cue in enumerate(srt.parse(text), 1))


def subtitle_segments(data: bytes, codec: str) -> dict[str, Any]:
    if data.startswith(b"\x00\x00\x01") and len(data) >= 9:
        data = data[9 + data[8]:]
    counts = Counter()
    pages = set()
    if codec == "dvb_subtitle" and len(data) >= 2 and data[0] == 0x20:
        offset = 2
        while offset + 6 <= len(data) and data[offset] == 15:
            kind = data[offset + 1]
            length = int.from_bytes(data[offset + 4:offset + 6], "big")
            if offset + 6 + length > len(data): counts["truncated_segments"] += 1; break
            counts[{0x10: "page_composition", 0x11: "region_composition", 0x12: "clut_definition", 0x13: "object_data", 0x14: "display_definition", 0x80: "end_of_display"}.get(kind, f"segment_0x{kind:02x}")] += 1
            pages.add(int.from_bytes(data[offset + 2:offset + 4], "big"))
            offset += 6 + length
    elif codec == "dvb_teletext" and data and 0x10 <= data[0] <= 0x1F:
        offset = 1
        while offset + 2 <= len(data):
            kind, length = data[offset:offset + 2]
            if offset + 2 + length > len(data): counts["truncated_data_units"] += 1; break
            counts[{2: "teletext_units", 3: "subtitle_units", 0xFF: "stuffing"}.get(kind, f"unit_{kind}")] += 1
            offset += 2 + length
    return {"counts": dict(counts), "page_ids": sorted(pages)}


def bitmap_ocr(folder: Path, binary: str) -> tuple[str, int]:
    cues = []
    limit = 200
    for metadata in sorted(folder.glob("*.xml")):
        tree = ElementTree.parse(metadata)
        for item in tree.iter("spu"):
            if len(cues) >= limit:
                break
            image = (metadata.parent / item.attrib.get("image", "")).resolve()
            if not image.is_relative_to(folder.resolve()) or not image.is_file():
                continue
            def stamp(value):
                if ":" in value:
                    return srt.srt_timestamp_to_timedelta(value.replace(".", ","))
                return datetime.timedelta(seconds=float(value))
            start, end = stamp(item.attrib["start"]), stamp(item.attrib["end"])
            result = subprocess.run(media._low([binary, str(image), "stdout", "-l", "eng", "--psm", "6"]), capture_output=True, timeout=30)
            if result.returncode == 0 and result.stdout.strip():
                cues.append(srt.Subtitle(len(cues) + 1, start, end, result.stdout.decode(errors="replace").strip()))
    return srt.compose(cues), len(cues)


def analyze(params: dict[str, Any], progress: Callable[[float], None]) -> dict[str, Any]:
    path, output = Path(params["path"]), Path(params["output_dir"])
    output.mkdir(parents=True, exist_ok=True)
    probe = media.probe(path)
    streams = probe["streams"]
    video_pids = {stream["pid"] for stream in streams if stream["type"] == "video" and stream.get("pid") is not None}
    scanners = {stream["pid"]: CaptionScanner(stream["codec"] in {"h264", "hevc"}) for stream in streams if stream.get("pid") in video_pids}
    buffers = {pid: bytearray() for pid in video_pids}
    subtitle_codecs = {stream["pid"]: stream["codec"] for stream in streams if stream["type"] == "subtitle" and stream.get("pid") is not None}
    subtitle_counts = {pid: Counter() for pid in subtitle_codecs}
    subtitle_pages = {pid: set() for pid in subtitle_codecs}
    buffers.update({pid: bytearray() for pid in subtitle_codecs})
    raw_files = {pid: (output / f"a53-pid-{pid}.bin").open("wb") for pid in video_pids}
    psi = TsAnalyzer()
    oversized = Counter()
    def flush(pid):
        if pid in scanners:
            for block in scanners[pid].feed(bytes(buffers[pid])):
                raw_files[pid].write(block)
        else:
            details = subtitle_segments(bytes(buffers[pid]), subtitle_codecs[pid])
            subtitle_counts[pid].update(details["counts"])
            subtitle_pages[pid].update(details["page_ids"])
        buffers[pid].clear()
    try:
        for number, packet in enumerate(iter_ts_packets(path)):
            pid = ((packet[1] & 31) << 8) | packet[2]
            if pid in {0, 17} or pid in psi.pmt_pids:
                psi.feed_packet(packet)
            if pid in buffers:
                mode = (packet[3] >> 4) & 3
                if mode not in (1, 3): continue
                offset = 4 if mode == 1 else 5 + packet[4]
                if offset >= 188: continue
                if packet[1] & 0x40:
                    flush(pid)
                if len(buffers[pid]) < 8 * 1024 * 1024:
                    buffers[pid].extend(packet[offset:])
                else: oversized[pid] += 1
            if number % 100000 == 0:
                progress(min(.45, (number * 188 / max(path.stat().st_size, 1)) * .45))
        for pid in buffers: flush(pid)
    finally:
        for handle in raw_files.values(): handle.close()
    progress(.5)
    warnings, tracks = [], []
    if oversized: warnings.append(f"Oversized video PES scan limits reached on PIDs {list(oversized)}")
    ccextractor = shutil.which("ccextractor")
    version = "unavailable"
    if ccextractor:
        result = subprocess.run([ccextractor, "--version"], capture_output=True, timeout=15)
        version = (result.stdout + result.stderr).decode(errors="replace").splitlines()[0]
        programs = sorted({stream["program"] for stream in streams if stream.get("program") is not None}) or [None]
        for program in programs:
            for fmt, secondary in (("srt", False), ("bin", False), ("scc", False), ("srt", True), ("scc", True)):
                stem = f"program-{program if program is not None else 'auto'}-{fmt}"
                if secondary: stem += "-cc2-cc4"
                folder = output / stem; folder.mkdir(exist_ok=True)
                command = media._low([ccextractor, "-12", *(["-cc2"] if secondary else ["-svc", "all"]), *(["-pn", str(program)] if program is not None else []),
                                      "-out=" + fmt, str(path), "-o", str(folder / ("captions." + fmt))])
                result = subprocess.run(command, cwd=folder, capture_output=True, timeout=600)
                (output / ("decoder-" + stem + ".log")).write_bytes((result.stdout + result.stderr)[-100000:])
                if result.returncode not in (0, 10):
                    warnings.append(f"CCExtractor program {program} {fmt} exit {result.returncode}; partial output not published")
                    continue
                for file in sorted(folder.rglob("*")):
                    if file.is_file():
                        target = output / (stem + "-" + file.name)
                        file.replace(target)
    else:
        warnings.append("CCExtractor is not installed; native 608/708 text extraction is unavailable")
    progress(.7)
    for stream in streams:
        if stream["type"] != "subtitle": continue
        index, codec = stream["index"], stream["codec"]
        target = output / f"subtitle-{index}-{codec}.mks"
        result = subprocess.run(media._low([media._tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                                           "-i", str(path), "-map", f"0:{index}", "-c", "copy", str(target)]), capture_output=True, timeout=600)
        if result.returncode:
            target.unlink(missing_ok=True)
            target = output / f"subtitle-{index}-{codec}.ts"
            result = subprocess.run(media._low([media._tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                                               "-i", str(path), "-map", f"0:{index}", "-c", "copy", "-f", "mpegts", str(target)]), capture_output=True, timeout=600)
            if result.returncode:
                target.unlink(missing_ok=True)
                warnings.append(f"Native export for {codec} stream {index}: {result.stderr.decode(errors='replace')[-350:]}")
        if codec not in {"dvb_subtitle", "dvd_subtitle", "hdmv_pgs_subtitle", "xsub"}:
            text = output / f"subtitle-{index}.srt"
            result = subprocess.run(media._low([media._tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                                               *(["-txt_format", "text", "-txt_page", "subtitle"] if codec == "dvb_teletext" else []),
                                               "-i", str(path), "-map", f"0:{index}", "-c:s", "srt", str(text)]), capture_output=True, timeout=600)
            if result.returncode: text.unlink(missing_ok=True); warnings.append(f"Text decoder unavailable for {codec} stream {index}")
        else:
            if codec == "dvb_subtitle" and ccextractor:
                folder = output / f"bitmap-{index}"
                folder.mkdir(exist_ok=True)
                result = subprocess.run(media._low([ccextractor, "-datapid", str(stream["pid"]), "-out=spupng",
                                                   str(path), "-o", str(folder / "subtitles.xml")]), cwd=folder, capture_output=True, timeout=600)
                if result.returncode in (0, 10):
                    with zipfile.ZipFile(output / f"bitmap-{index}.zip", "w", zipfile.ZIP_DEFLATED) as archive:
                        for file in folder.rglob("*"):
                            if file.is_file(): archive.write(file, file.relative_to(folder))
                    ocr = shutil.which("tesseract")
                    if ocr:
                        try:
                            text, count = bitmap_ocr(folder, ocr)
                            (output / f"subtitle-{index}-ocr-eng.srt").write_text(text)
                            warnings.append(f"PID {stream.get('pid')}: OCR-derived English text ({count} cues, up to 200); verify against the native bitmap export")
                        except (ValueError, KeyError) as exc:
                            warnings.append(f"PID {stream.get('pid')}: bitmap export available; OCR timing decode failed: {exc}")
                    else: warnings.append(f"PID {stream.get('pid')}: native PNG/XML export available; install Tesseract for OCR text")
                else:
                    warnings.append(f"PID {stream.get('pid')}: native track exported; bitmap rendering failed with exit {result.returncode}")
            else:
                warnings.append(f"{codec} PID {stream.get('pid')}: native track export supported; OCR rendering for this bitmap codec is not available")
    for file in sorted(output.glob("*.srt")):
        try:
            text = file.read_text(encoding="utf-8-sig", errors="replace")
            report = cue_report(text)
            file.with_suffix(".vtt").write_text(webvtt(text))
            tracks.append({"file": file.name, "time_reference": "decoder-relative", "replacement_characters": text.count("\ufffd"), **report})
        except (ValueError, srt.SRTParseError) as exc:
            warnings.append(f"Cannot parse {file.name}: {exc}")
    signaling = [pmt for pmt in psi.pmts.values()]
    inventory = [{**stream, "transport": scanners[stream["pid"]].report() if stream.get("pid") in scanners else
                  {"counts": dict(subtitle_counts[stream["pid"]]), "page_ids": sorted(subtitle_pages[stream["pid"]])} if stream.get("pid") in subtitle_codecs else None}
                 for stream in streams if stream["type"] in {"video", "subtitle"}]
    for pmt in signaling:
        for stream in pmt.get("streams", []):
            if stream.get("stream_type") == 0x82 and not any(item.get("pid") == stream["pid"] for item in inventory):
                inventory.append({"pid": stream["pid"], "program": pmt.get("program_number"), "codec": "SCTE-27", "type": "subtitle", "transport": {"classification": "Signaled SCTE-27; rendering backend unavailable"}})
                warnings.append(f"SCTE-27 PID {stream['pid']} is signaled but no rendering decoder is installed; original TS export retains it")
    report = {"path": str(path), "inventory": inventory, "signaling": signaling, "tracks": tracks, "warnings": warnings,
              "backends": {"ffmpeg": media._tool("ffmpeg"), "ccextractor": version, "ocr": shutil.which("tesseract") or "unavailable"},
              "notes": ["A/53 compatibility bytes distinguish 608 from native DTVCC/708 service blocks. Signaling alone does not prove that captions are present.",
                        "SRT/WebVTT preserve text/timing, not every 708 window/style. Native binary/SCC exports preserve supported caption control data.",
                        "Cue timestamps are decoder-relative; their origin can differ from the capture's first timestamp. Inspector cue jumps are approximate.",
                        "Bitmap subtitles require OCR for text; burned-in text, SCTE-27 rendering and encrypted tracks are not silently reported as decoded."]}
    (output / "report.json").write_text(json.dumps(report, indent=2))
    files = [file for file in output.iterdir() if file.is_file() and file.stat().st_size]
    if sum(file.stat().st_size for file in files) > 256 * 1024 * 1024:
        raise ValueError("Caption exports exceed the 256 MiB safety limit")
    with zipfile.ZipFile(output / "captions.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        for file in files: archive.write(file, file.name)
    report["artifacts"] = [{"file": file.name, "bytes": file.stat().st_size} for file in output.iterdir() if file.is_file() and file.stat().st_size]
    progress(1)
    return report