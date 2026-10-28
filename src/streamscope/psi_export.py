from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterable

TABLE_NAMES = {
    0x00: "PAT", 0x01: "CAT", 0x02: "PMT", 0x03: "TSDT", 0x40: "NIT actual", 0x41: "NIT other", 0x42: "SDT actual",
    0x46: "SDT other", 0x4A: "BAT", 0x4E: "EIT p/f actual", 0x4F: "EIT p/f other", 0x70: "TDT", 0x71: "RST",
    0x72: "ST", 0x73: "TOT", 0xC7: "ATSC MGT", 0xC8: "ATSC TVCT", 0xC9: "ATSC CVCT", 0xCA: "ATSC RRT",
    0xCB: "ATSC EIT", 0xCC: "ATSC ETT", 0xCD: "ATSC STT", 0xFC: "SCTE-35 splice_info",
}


def table_name(table_id: int) -> str:
    if 0x50 <= table_id <= 0x5F:
        return "EIT schedule actual"
    if 0x60 <= table_id <= 0x6F:
        return "EIT schedule other"
    return TABLE_NAMES.get(table_id, f"table 0x{table_id:02X}")


def select(sections: list[dict[str, Any]], pid: int | None = None, table_id: int | None = None,
           index: int | None = None) -> list[dict[str, Any]]:
    if index is not None:
        if not 0 <= index < len(sections):
            raise ValueError("section index out of range")
        return [sections[index]]
    return [s for s in sections if (pid is None or s["pid"] == pid) and (table_id is None or s["table_id"] == table_id)]


def to_bin(sections: Iterable[dict[str, Any]]) -> bytes:
    """Concatenated raw sections: the binary section-file format used by TSDuck (tstabcomp/tstables --bin)."""
    return b"".join(bytes.fromhex(s["hex"]) for s in sections)


def _comment(section: dict[str, Any]) -> str:
    parts = [f"PID 0x{section['pid']:04X} ({section['pid']})", f"table_id 0x{section['table_id']:02X} {table_name(section['table_id'])}"]
    if section.get("table_id_ext") is not None:
        parts.append(f"ext 0x{section['table_id_ext']:04X} v{section['version']} sec {section['section_number']}/{section['last_section_number']}")
    parts.append(f"{section['length']} bytes")
    parts.append(f"first at packet {section['first_packet']}" + (f" ({section['stream_time_s']:.3f} s)" if section.get("stream_time_s") is not None else ""))
    parts.append(f"seen {section['count']}x")
    if section.get("crc_ok") is not None:
        parts.append("CRC OK" if section["crc_ok"] else "CRC ERROR")
    return " | ".join(parts).replace("--", "- -")


def _hex_lines(data: bytes, indent: str) -> str:
    rows = [" ".join(f"{b:02X}" for b in data[i:i + 16]) for i in range(0, len(data), 16)]
    return "\n".join(indent + row for row in rows)


def to_generic_xml(sections: list[dict[str, Any]], source: str = "") -> str:
    """Lossless TSDuck XML: generic tables reproduce the exact section bytes when compiled with tstabcomp."""
    out = ['<?xml version="1.0" encoding="UTF-8"?>', "<tsduck>"]
    if source:
        out.append(f"  <!-- StreamInsight PSI/SI export of {source.replace('--', '- -')} -->")
    groups: list[list[dict[str, Any]]] = []
    for s in sections:
        data = bytes.fromhex(s["hex"])
        previous = groups[-1] if groups else None
        if (s["long"] and previous and previous[-1]["long"] and previous[-1]["pid"] == s["pid"]
                and all(previous[-1][k] == s[k] for k in ("table_id", "table_id_ext", "version", "current", "last_section_number"))
                and s["section_number"] == previous[-1]["section_number"] + 1
                and bytes.fromhex(previous[-1]["hex"])[1] & 0x40 == data[1] & 0x40):
            previous.append(s)
        else:
            groups.append([s])
    for group in groups:
        first = group[0]
        data = bytes.fromhex(first["hex"])
        private = "true" if data[1] & 0x40 else "false"
        for s in group:
            out.append(f"  <!-- {_comment(s)} -->")
        if first["long"] and first["section_number"] == 0 and group[-1]["section_number"] == first["last_section_number"]:
            out.append(f'  <generic_long_table table_id="0x{first["table_id"]:02X}" table_id_ext="0x{first["table_id_ext"]:04X}" '
                       f'version="{first["version"]}" current="{str(first["current"]).lower()}" private="{private}">')
            for s in group:
                raw = bytes.fromhex(s["hex"])
                out += ["    <section>", _hex_lines(raw[8:-4], "      "), "    </section>"]
            out.append("  </generic_long_table>")
        else:
            for s in group:
                raw = bytes.fromhex(s["hex"])
                if s["long"]:
                    out.append(f"  <!-- incomplete multi-section table: section {s['section_number']} kept as raw short form -->")
                out.append(f'  <generic_short_table table_id="0x{raw[0]:02X}" private="{"true" if raw[1] & 0x40 else "false"}">')
                out += [_hex_lines(raw[3:], "    "), "  </generic_short_table>"]
    out.append("</tsduck>")
    return "\n".join(out) + "\n"


def to_decoded_xml(sections: list[dict[str, Any]], source: str = "") -> tuple[str, str]:
    """Fully decoded TSDuck XML via tstabcomp when available; falls back to the lossless generic form."""
    tool = shutil.which("tstabcomp")
    if not tool:
        return to_generic_xml(sections, source), "generic (tstabcomp not installed)"
    with tempfile.TemporaryDirectory(prefix="streamscope-psi-") as work:
        binary, xml = Path(work) / "sections.bin", Path(work) / "sections.xml"
        binary.write_bytes(to_bin(sections))
        process = subprocess.run([tool, "-d", str(binary), "-o", str(xml)], capture_output=True, text=True, timeout=60, check=False)
        if process.returncode or not xml.is_file():
            return to_generic_xml(sections, source), "generic (tstabcomp failed: " + process.stderr.strip()[:200] + ")"
        text = xml.read_text(encoding="utf-8")
    summary = "\n".join(f"       {_comment(s)}" for s in sections)
    header = f"  <!-- StreamInsight PSI/SI export of {source.replace('--', '- -')} (decoded by TSDuck tstabcomp)\n{summary}\n  -->\n"
    return text.replace("<tsduck>\n", "<tsduck>\n" + header, 1), "decoded (TSDuck)"
