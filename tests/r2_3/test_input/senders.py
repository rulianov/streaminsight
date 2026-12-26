"""Synthetic senders on loopback for the input test."""
from __future__ import annotations

import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

FFMPEG = shutil.which("ffmpeg")
SRT_TOOL = shutil.which("srt-live-transmit")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def make_ts(folder: Path, seconds: int = 4) -> Path:
    path = folder / "sample.ts"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=500:sample_rate=48000", "-t", str(seconds), "-c:v", "mpeg2video",
                    "-g", "12", "-b:v", "1M", "-c:a", "aac", "-ac", "2", "-metadata:s:a:0", "language=eng",
                    "-f", "mpegts", str(path)], check=True)
    return path


class UdpSender(threading.Thread):
    """Sends the file in a loop at about `bitrate` until closed."""

    def __init__(self, port: int, data: bytes, bitrate: float = 2_000_000) -> None:
        super().__init__(daemon=True)
        self.port, self.data, self.bitrate = port, data, bitrate
        self.done = threading.Event()

    def run(self) -> None:
        size = 7 * 188
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            started, sent = time.monotonic(), 0
            while not self.done.is_set():
                for offset in range(0, len(self.data), size):
                    sock.sendto(self.data[offset:offset + size], ("127.0.0.1", self.port))
                    sent += size
                    ahead = sent * 8 / self.bitrate - (time.monotonic() - started)
                    if ahead > 0 and self.done.wait(ahead):
                        return

    def __enter__(self) -> "UdpSender":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.done.set()
        self.join(5)


class SrtSender:
    """An SRT listener (srt-live-transmit) that sends what a UDP sender gives it."""

    def __init__(self, data: bytes, passphrase: str = "") -> None:
        self.port, udp = free_port(), free_port()
        query = "?mode=listener" + (f"&passphrase={passphrase}" if passphrase else "")
        self.process = subprocess.Popen([SRT_TOOL, "-ll:fatal", f"udp://127.0.0.1:{udp}", f"srt://127.0.0.1:{self.port}{query}"],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.udp = UdpSender(udp, data)

    def __enter__(self) -> "SrtSender":
        time.sleep(0.5)
        self.udp.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.udp.__exit__()
        self.process.kill()
        self.process.wait()
