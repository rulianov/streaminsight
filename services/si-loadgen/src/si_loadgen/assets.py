"""Build the TS assets at image build (Kaniko): a 10 s CBR service per profile (testsrc2 + sine, H.264 + AAC, `-muxrate` = profile, `pcr_period 40`) in /opt/si-loadgen/ts/<mbps>.ts.

The build FAILS unless each file parses as a loop (TsLoop.parse) at the profile rate +-3 %, so a wrong asset never reaches the bench.
"""
from __future__ import annotations

import subprocess
from pathlib import Path


def ffmpeg_command(mbps: int, out: str, seconds: int = 10, ffmpeg: str = "ffmpeg") -> list[str]:
    rate = mbps * 1_000_000
    video = int(rate * 0.85)
    return [ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", str(seconds), "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-g", "50", "-bf", "2",
            "-b:v", str(video), "-maxrate", str(video), "-bufsize", str(video // 2), "-x264-params", "nal-hrd=cbr:force-cfr=1",
            "-c:a", "aac", "-b:a", "128k", "-f", "mpegts", "-muxrate", str(rate), "-pcr_period", "40", "-mpegts_flags", "+pat_pmt_at_frames", out]


def check_asset(path: str, mbps: int, tolerance: float = 0.03) -> float:
    from .ts import TsLoop
    loop = TsLoop.parse(Path(path).read_bytes())
    actual = loop.rate_bps / 1e6
    if abs(actual - mbps) > tolerance * mbps:
        raise SystemExit(f"{path}: {actual:.2f} Mb/s, expected {mbps} Mb/s +-{tolerance:.0%}")
    return actual


def build(out_dir: str, profiles: list[int], seconds: int = 10, ffmpeg: str = "ffmpeg") -> dict[int, float]:      # pragma: no cover (needs ffmpeg)
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    result = {}
    for mbps in profiles:
        out = str(Path(out_dir) / f"{mbps}.ts")
        subprocess.run(ffmpeg_command(mbps, out, seconds, ffmpeg), check=True)
        result[mbps] = check_asset(out, mbps)
    return result
