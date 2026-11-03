#!/usr/bin/env python3
"""Write a short MPEG-TS with CEA-608 (A/53 in SEI) and native CEA-708 caption data to OUT.
Copied from the generator in tests/test_accessibility.py (CaptionTests.test_real_transport_608_708_...), unchanged in
substance: testsrc2 H.264 with access-unit delimiters, one SEI user-data message injected before each picture.
usage: make_captions_ts.py OUT [SECONDS=4]     (needs ffmpeg on PATH; run inside legacy-core, stdlib only)"""
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

out, seconds = Path(sys.argv[1]), sys.argv[2] if len(sys.argv) > 2 else "4"
ffmpeg = shutil.which("ffmpeg")
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    source = root / "source.h264"
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=352x288:rate=25",
                    "-t", seconds, "-c:v", "libx264", "-g", "25", "-bf", "0", "-x264-params", "aud=1:repeat-headers=1",
                    "-f", "h264", str(source)], check=True)
    raw, result, last = source.read_bytes(), bytearray(), 0
    words = {2: "9420", 3: "9420", 4: "94ae", 5: "94ae", 6: "c8e9", 7: "942f", 8: "942f", 60: "942c", 61: "942c"}

    def dtvcc(sequence, commands):
        block = bytes([0x20 | len(commands)]) + commands
        if len(block) % 2 == 0:
            block += b"\x00"
        packet = bytes([0xff, sequence << 6 | (len(block) + 1) // 2, block[0]])
        return packet + b"".join(bytes([0xfe, block[i], block[i + 1]]) for i in range(1, len(block), 2))

    def escape(payload):
        escaped, zeros = bytearray(), 0
        for value in payload:
            if zeros >= 2 and value <= 3:
                escaped.append(3)
                zeros = 0
            escaped.append(value)
            zeros = zeros + 1 if value == 0 else 0
        return bytes(escaped)

    for number, match in enumerate(re.finditer(bytes.fromhex("0000000109"), raw)):
        position = match.start()
        result.extend(raw[last:position])
        triplets = bytes.fromhex("fc" + words.get(number, "8080"))
        if number == 10:
            triplets += dtvcc(0, bytes.fromhex("98200000021f008048498901"))
        if number == 70:
            triplets += dtvcc(1, bytes.fromhex("8a01"))
        payload = bytes.fromhex("b500314741393403") + bytes([0x40 | len(triplets) // 3, 0xff]) + triplets + b"\xff"
        result.extend(bytes.fromhex("0000000106") + escape(bytes([4, len(payload)]) + payload + b"\x80"))
        last = position
    result.extend(raw[last:])
    injected = root / "captions.h264"
    injected.write_bytes(result)
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-r", "25", "-i", str(injected), "-c:v", "copy",
                    "-f", "mpegts", str(out)], check=True)
print(out, out.stat().st_size)
