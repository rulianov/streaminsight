"""Generated transport streams for the TR 101 290 checks (2.10.0): a small constant-rate DVB or ATSC multiplex, with one
fault at a time. `build()` returns [(stream time in s, packet)] and `live()` / `as_file()` feed the analyzer."""
from __future__ import annotations

import tempfile
from pathlib import Path

from streamscope.analyzer import TsAnalyzer, analyze_file, mpeg_crc32

PMT_PID, VIDEO, AUDIO, NULL = 0x100, 0x101, 0x102, 0x1FFF
RATE = 1000                     # packets per second: constant, so the PCR accuracy is measurable
START_S = 10.0


def long_section(table_id: int, extension: int, body: bytes = b"", number: int = 0, last: int = 0) -> bytes:
    length = 5 + len(body) + 4
    data = bytes([table_id, 0xB0 | (length >> 8), length & 0xFF, extension >> 8, extension & 0xFF, 0xC1, number, last]) + body
    return data + mpeg_crc32(data).to_bytes(4, "big")


def short_section(table_id: int, body: bytes, crc: bool = False) -> bytes:
    length = len(body) + (4 if crc else 0)
    data = bytes([table_id, 0x70 | (length >> 8), length & 0xFF]) + body
    return data + mpeg_crc32(data).to_bytes(4, "big") if crc else data


PAT = long_section(0x00, 1, bytes([0, 1, 0xE0 | (PMT_PID >> 8), PMT_PID & 0xFF]))
PMT = long_section(0x02, 1, bytes([0xE0 | (VIDEO >> 8), VIDEO & 0xFF, 0xF0, 0, 0x1B, 0xE0 | (VIDEO >> 8), VIDEO & 0xFF, 0xF0, 0,
                                   0x0F, 0xE0 | (AUDIO >> 8), AUDIO & 0xFF, 0xF0, 0]))
SDT = long_section(0x42, 1, bytes([0, 1, 0xFF, 0, 1, 0xFC, 0x80, 0]))
SDT_OTHER = long_section(0x46, 2, bytes([0, 1, 0xFF, 0, 2, 0xFC, 0x80, 0]))
NIT = long_section(0x40, 1, bytes([0xF0, 0, 0xF0, 0]))
NIT_OTHER = long_section(0x41, 2, bytes([0xF0, 0, 0xF0, 0]))
EIT_PRESENT = long_section(0x4E, 1, bytes([0, 1, 0, 1, 1, 0x4E]), 0, 1)
EIT_FOLLOWING = long_section(0x4E, 1, bytes([0, 1, 0, 1, 1, 0x4E]), 1, 1)
EIT_OTHER = long_section(0x4F, 2, bytes([0, 2, 0, 1, 1, 0x4F]), 0, 1)
TDT = short_section(0x70, bytes(5))
TOT = short_section(0x73, bytes(5) + bytes([0xF0, 0]), crc=True)
RST = short_section(0x71, bytes(9))

# name -> (PID, section, period in s, offset in s)
DVB_TABLES = {"pat": (0, PAT, 0.1, 0.000), "pmt": (PMT_PID, PMT, 0.1, 0.010), "sdt": (0x11, SDT, 1.0, 0.030),
              "nit": (0x10, NIT, 5.0, 0.050), "eit_p": (0x12, EIT_PRESENT, 1.0, 0.070), "eit_f": (0x12, EIT_FOLLOWING, 1.0, 0.130),
              "tdt": (0x14, TDT, 10.0, 0.200), "tot": (0x14, TOT, 10.0, 0.400), "rst": (0x13, RST, 20.0, 0.300)}
ATSC_TABLES = {name: DVB_TABLES[name] for name in ("pat", "pmt")}


def packet(pid: int, cc: int, payload: bytes, start: bool = False, pcr: int | None = None, scrambled: bool = False) -> bytes:
    field = b""
    if pcr is not None:
        base, ext = divmod(pcr, 300)
        field = bytes([7, 0x10]) + ((base << 15) | 0x7E00 | ext).to_bytes(6, "big")
    head = bytes([0x47, (0x40 if start else 0) | (pid >> 8), pid & 0xFF,
                  (0x80 if scrambled else 0) | (0x30 if field else 0x10) | (cc & 0x0F)])
    room = 184 - len(field)
    return head + field + payload[:room] + b"\xff" * (room - len(payload[:room]))


def pes(stream_id: int, pts: int) -> bytes:
    stamp = bytes([0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, 0x01 | ((pts >> 14) & 0xFE), (pts >> 7) & 0xFF,
                   0x01 | ((pts << 1) & 0xFE)])
    return bytes([0, 0, 1, stream_id, 0, 0, 0x80, 0x80, 5]) + stamp + bytes(100)


def build(seconds: float, dvb: bool = True, tables: dict | None = None, change=None) -> list[tuple[float, bytes]]:
    """PCR and video every 20 ms, audio every 40 ms, the tables at their periods, the rest null packets.

    `tables` adds, replaces or (value None) removes entries of the table list. `change(t, what, item)` may alter one packet's
    description (a dict) or drop it by returning None."""
    wanted = {**(DVB_TABLES if dvb else ATSC_TABLES), **(tables or {})}
    slots: dict[int, tuple[str, dict]] = {}

    def place(index: int, what: str, item: dict) -> None:
        while index in slots:
            index += 1
        slots[index] = (what, item)

    total = int(seconds * RATE)
    for name, spec in wanted.items():
        if spec is None:
            continue
        pid, section, period, offset = spec
        k = 0
        while (index := round((offset + k * period) * RATE)) < total:
            place(index, name, {"pid": pid, "payload": b"\x00" + section, "start": True})
            k += 1
    for k in range(int(seconds * 50)):
        place(k * 20 + 2, "video", {"pid": VIDEO, "start": True, "pcr": True, "lead": 0.2, "sid": 0xE0})
    for k in range(int(seconds * 25)):
        place(k * 40 + 5, "audio", {"pid": AUDIO, "start": True, "lead": 0.2, "sid": 0xC0})
    counters: dict[int, int] = {}
    out = []
    for index in range(total):
        t = index / RATE
        what, item = slots.get(index, ("null", {"pid": NULL, "payload": b""}))
        item = dict(item)
        if change:
            item = change(t, what, item)
            if item is None:
                what, item = "null", {"pid": NULL, "payload": b""}
        pid = item["pid"]
        cc = counters.get(pid, 0)
        counters[pid] = cc + 1
        clock = round((START_S + t) * 27_000_000)
        pcr = None
        if item.get("pcr"):
            pcr = clock + item.get("pcr_shift", 0)
        payload = item.get("payload")
        if "sid" in item:
            payload = pes(item["sid"], round((START_S + t + item["lead"]) * 90_000)) if item.get("pts", True) else bytes(120)
        data = packet(pid, cc + item.get("cc_shift", 0), payload, item.get("start", False), pcr, item.get("scrambled", False))
        if item.get("bad_sync"):
            data = b"\x48" + data[1:]
        if item.get("tei"):
            data = data[:1] + bytes([data[1] | 0x80]) + data[2:]
        if item.get("damage"):
            data = data[:10] + bytes([data[10] ^ 0x01]) + data[11:]
        out.append((t, data))
    return out


def live(stream: list[tuple[float, bytes]], profile: str = "dvb", limit: float = 100.0) -> TsAnalyzer:
    analyzer = TsAnalyzer(psi_profile=profile, pcr_repetition_limit_ms=limit, network=True)
    for start in range(0, len(stream) - 6, 7):
        group = stream[start:start + 7]
        analyzer.feed_datagram(b"".join(p for _, p in group), arrival=1_000_000.0 + group[-1][0])
    return analyzer


def raised(analyzer: TsAnalyzer) -> set[str]:
    return {code for code, count in analyzer.errors.items() if count}


def as_file(stream: list[tuple[float, bytes]]) -> set[str]:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "s.ts"
        path.write_bytes(b"".join(p for _, p in stream))
        result = analyze_file(path)
    return {row["code"] for row in result["tr101290"] if row["count"]}
