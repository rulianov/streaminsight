"""Synthetic MPTS fixtures for the cycle 26 tests (FFmpeg only, deterministic).

    python tests/cycle26/make_mpts.py DIR [--all]

same.ts      12 s, services 101 "Ref" 1280x720 (PIDs 0x101/0x102), 202 "Enc" 960x540 crf 32 (0x201/0x202),
             303 "Radio" (audio only, 0x301)
ref.ts/enc.ts SPTS remuxes (-c copy) of services 101 and 202
reordered.ts same.ts with the PMT of service 101 dropped from the leading slice (PMT order differs from the file)
cut.ts       (--all) 6 x 1080p25 MPTS at 80 Mb/s, starts mid-GOP, first keyframe beyond 5 MB (the default probe finds no picture size)
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def make_same(out: Path, seconds: int = 12) -> Path:
    target = out / "same.ts"
    if target.exists():
        return target
    ref, enc = out / "_ref.mp4", out / "_enc.mp4"
    src = f"testsrc2=size=1280x720:rate=25:duration={seconds}"
    ffmpeg("-f", "lavfi", "-i", src, "-vf", "noise=alls=3:allf=t", "-c:v", "libx264", "-preset", "veryfast",
           "-crf", "20", "-g", "50", "-pix_fmt", "yuv420p", str(ref))
    ffmpeg("-i", str(ref), "-vf", "scale=960:540", "-c:v", "libx264", "-preset", "veryfast", "-crf", "32",
           "-g", "50", "-pix_fmt", "yuv420p", str(enc))
    ffmpeg("-i", str(ref), "-i", str(enc), "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
           "-f", "lavfi", "-i", f"sine=frequency=880:duration={seconds}",
           "-f", "lavfi", "-i", f"sine=frequency=220:duration={seconds}",
           "-map", "0:v", "-map", "2:a", "-map", "1:v", "-map", "3:a", "-map", "4:a",
           "-program", "title=Ref:program_num=101:st=0:st=1", "-program", "title=Enc:program_num=202:st=2:st=3",
           "-program", "title=Radio:program_num=303:st=4",
           "-c:v", "copy", "-c:a", "aac", "-b:a", "64k",
           "-streamid", "0:257", "-streamid", "1:258", "-streamid", "2:513", "-streamid", "3:514",
           "-streamid", "4:769",
           "-mpegts_pmt_start_pid", "4096", "-f", "mpegts", str(target))
    ref.unlink()
    enc.unlink()
    return target


def make_spts(out: Path, source: Path) -> None:
    for name, vpid in (("ref.ts", "0x101"), ("enc.ts", "0x201")):
        target = out / name
        if not target.exists():
            ffmpeg("-i", str(source), "-map", f"0:i:{vpid}", "-c", "copy", "-f", "mpegts", str(target))


def drop_pmt(source: Path, target: Path, pmt_pid: int, keep_first: int = 0, limit: int = 2_000_000) -> None:
    """Copy `limit` bytes, removing every PMT packet of `pmt_pid` after the first `keep_first` of them."""
    data = source.read_bytes()[:limit]
    out, seen = bytearray(), 0
    for off in range(0, len(data) - 187, 188):
        pkt = data[off:off + 188]
        if pkt[0] == 0x47 and (((pkt[1] & 0x1F) << 8) | pkt[2]) == pmt_pid:
            seen += 1
            if seen > keep_first:
                continue
        out += pkt
    target.write_bytes(bytes(out))


def make_cut(out: Path) -> Path:
    target = out / "cut.ts"
    if target.exists():
        return target
    full = out / "_cutfull.ts"
    args: list[str] = []
    maps: list[str] = []
    programs: list[str] = []
    ids: list[str] = []
    for i in range(6):
        args += ["-f", "lavfi", "-i", f"testsrc2=size=1920x1080:rate=25:duration=6,noise=alls=10:allf=t"]
        maps += ["-map", f"{i}:v"]
        programs += ["-program", f"title=S{i + 1}:program_num={i + 1}:st={i}"]
        ids += ["-streamid", f"{i}:{256 + i}"]
    ffmpeg(*args, *maps, *programs, *ids, "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "12M",
           "-maxrate", "12M", "-bufsize", "12M", "-g", "75", "-pix_fmt", "yuv420p", "-muxrate", "80M",
           "-f", "mpegts", str(full))
    data = full.read_bytes()
    # Starts inside the first GOP: the first keyframe of every service is about 24 MB in (beyond the default
    # 5 MB probe window), so only the deep probe sees the picture sizes.
    start = 3_000_000 // 188 * 188
    target.write_bytes(data[start:])
    full.unlink()
    return target


def main_for(out: Path, cut: bool = True) -> None:
    out.mkdir(parents=True, exist_ok=True)
    same = make_same(out)
    make_spts(out, same)
    if not (out / "reordered.ts").exists():
        drop_pmt(same, out / "reordered.ts", 4096)
    if cut:
        make_cut(out)


def main() -> None:
    main_for(Path(sys.argv[1]), "--all" in sys.argv)
    print("\n".join(sorted(p.name for p in Path(sys.argv[1]).glob("*.ts"))))


if __name__ == "__main__":
    main()
