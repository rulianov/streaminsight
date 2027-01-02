"""Test an input before it is saved (2.3.0, docs/design/product-implementation-plan.md 4.1).

POST /api/inputs/test {url, interface, link_mode, srt_latency_ms, passphrase, encryption_bits, rist_buffer_ms} -> 202 {"id"}
GET  /api/inputs/test/{id} -> {state, receiving, bitrate_bps, video, audio, psi_profile, suggested, error}

The request is checked exactly like a saved input (MonitorManager.validate_stream), so only udp, rtp, srt and rist can be
reached. The receiver of a real input listens for LISTEN_S seconds, in a process of its own that is gone after HARD_LIMIT_S at
the latest. At most MAX_TESTS run at a time. Nothing is saved, no alarm is raised and the passphrase is never logged, never
echoed and never part of an error text (tool output is not passed on).

Docker: LocalTests below. Kubernetes: probe-gateway calls `serve` with its own backend (source-controller starts a probe pod,
which calls `listen`).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from ipaddress import ip_address
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from urllib.parse import urlsplit

PATH = "/api/inputs/test"
FIELDS = ("url", "interface", "link_mode", "srt_latency_ms", "passphrase", "encryption_bits", "rist_buffer_ms")
SCHEMES = ("udp", "rtp", "srt", "rist")
LISTEN_S = 8.0
HARD_LIMIT_S = 45.0
MAX_TESTS = 2
KEEP_S = 600.0                      # how long a result can be read
MAX_REQUEST = 8 * 1024
MAX_PROBE_BYTES = 32 << 20          # what FFprobe gets to see
MAX_VIDEO, MAX_AUDIO = 8, 16

SCHEME_ERROR = "url must be udp, rtp, srt or rist"
BUSY_ERROR = "two tests are already running; try again in a moment"
UNKNOWN_ERROR = "unknown test"
NOTHING = f"Nothing arrived in {LISTEN_S:g} seconds."
NOT_TS = "Data arrived, but it is not an MPEG transport stream."
NO_CONNECTION = "No connection: the sender did not answer or refused it. Check the address, port and passphrase."
REFUSED = "The sender refused the connection (wrong passphrase?)."
TOO_LONG = f"The test did not finish within {HARD_LIMIT_S:g} seconds."
NOT_RUN = "The test could not be run."

CODECS = {"h264": "H.264", "hevc": "HEVC", "vvc": "VVC", "mpeg2video": "MPEG-2", "mpeg1video": "MPEG-1", "av1": "AV1",
          "jpegxs": "JPEG XS", "aac": "AAC", "aac_latm": "AAC", "mp2": "MPEG audio", "mp3": "MP3", "ac3": "AC-3",
          "eac3": "E-AC-3", "ac4": "AC-4", "opus": "Opus", "s302m": "PCM"}


# ------------------------------------------------------------------------------------------------------------- the request
def parse_request(body: Any) -> dict[str, Any]:
    """The request with the settings of a saved input applied (mode and passphrase move out of the URL). ValueError: refused."""
    from .monitor import MonitorManager

    if not isinstance(body, dict):
        raise ValueError("send the input as a JSON object")
    unknown = sorted(set(body) - set(FIELDS))
    if unknown:
        raise ValueError(f"unknown setting(s): {', '.join(unknown)[:200]}")
    data = {key: body[key] for key in FIELDS if body.get(key) is not None}
    url = data.get("url")
    if not isinstance(url, str) or "://" not in url or url.split("://", 1)[0].lower() not in SCHEMES:
        raise ValueError(SCHEME_ERROR)
    if len(url) > 2048 or not url.isprintable() or any(c.isspace() for c in url):
        raise ValueError("url may not contain spaces or control characters")
    for key in ("interface", "link_mode", "passphrase"):
        if not isinstance(data.get(key, ""), str):
            raise ValueError(f"{key} must be text")
    for key in ("srt_latency_ms", "encryption_bits", "rist_buffer_ms"):
        if type(data.get(key, 0)) is not int:
            raise ValueError(f"{key} must be a whole number")
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{0,63}", data.get("interface", "")):
        raise ValueError("interface is not a name or address")
    data["link_mode"] = data.get("link_mode") or "caller"
    config = MonitorManager.validate_stream(SimpleNamespace(settings={}),
                                            {**data, "id": "input-test", "name": "Input test"})
    return {key: getattr(config, key) for key in FIELDS}


def _binding(url: str, link_mode: str) -> tuple[int, bool] | None:
    """(local UDP port, is a multicast group) an input binds; None for a caller."""
    parts = urlsplit(url)
    if parts.scheme.lower() in ("udp", "rtp"):
        try:
            multicast = ip_address(parts.hostname or "").is_multicast
        except ValueError:
            multicast = False
    elif link_mode == "listener":
        multicast = False
    else:
        return None
    return (parts.port, multicast) if parts.port else None


def port_in_use(request: dict[str, Any], streams: list[dict[str, Any]]) -> bool:
    """Would the test take packets away from a running input? Two receivers of one unicast port do not both get them."""
    mine = _binding(request["url"], request["link_mode"])
    if mine is None:
        return False
    for item in streams:
        if not item.get("enabled", True):
            continue
        try:
            other = _binding(str(item.get("url", "")), item.get("link_mode", "caller"))
        except ValueError:
            continue
        if other and other[0] == mine[0] and not (mine[1] and other[1]):
            return True
    return False


# ------------------------------------------------------------------------------------------------------------- listening
def result(state: str = "done", error: str = "", **fields: Any) -> dict[str, Any]:
    return {"state": state, "receiving": False, "bitrate_bps": 0, "video": [], "audio": [], "psi_profile": None,
            "suggested": None, "error": error, **fields}


class _NoStore:
    """A tested input leaves no trace: no samples, no alarms, no events."""

    def metric(self, *args: Any, **kwargs: Any) -> None:
        pass

    alarm = scte35 = pid_metrics = tr101290_minute = metric


def listen(config: Any, seconds: float = LISTEN_S, folder: str | None = None) -> dict[str, Any]:
    """Run the receiver of a real input for `seconds` and say what arrived. `config` is a StreamConfig."""
    from .monitor import StreamWorker

    with tempfile.TemporaryDirectory(dir=folder) as temp:
        config.capture_seconds = max(10, int(seconds) + 2)
        worker = StreamWorker(config, _NoStore(), Path(temp))
        first: tuple[float, int] | None = None
        worker.start()
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and worker.is_alive():
            if first is None and worker.analyzer.packets:
                first = (time.monotonic(), worker.analyzer.bytes)
            time.sleep(0.05)
        end, total = time.monotonic(), worker.analyzer.bytes
        status, error = worker.status, worker.error
        worker.stop()
        worker.join(timeout=10)
        analyzer = worker.analyzer
        if not analyzer.packets:
            return _nothing(config, status, error, bool(worker.last_packet_at))
        bitrate = 0
        if first and end - first[0] >= 0.5:
            bitrate = round((total - first[1]) * 8 / (end - first[0]))
        with worker.lock:
            ring = [data for _, data in worker.ring]
        return _summary(analyzer, bitrate, _ffprobe(ring, Path(temp)))


def _nothing(config: Any, status: str, error: str, data_arrived: bool) -> dict[str, Any]:
    """No transport stream packet. Tool output is never repeated: it can contain the URL with the passphrase."""
    if status == "failed":
        low = error.lower()
        if "address already in use" in low:
            return result("failed", "The port is already in use.")
        if "has no ipv4 address" in low:
            return result("failed", "The network interface does not exist or has no IPv4 address.")
        if "permission denied" in low:
            return result("failed", "The port may not be used (ports below 1024 need more rights).")
        return result("failed", "The input could not be opened. Check the address, port and interface.")
    if data_arrived:
        return result(error=NOT_TS)
    link = urlsplit(config.url).scheme.lower() in ("srt", "rist")
    if link and config.link_mode == "caller" and status in ("connecting", "reconnecting"):
        low = error.lower()
        if config.passphrase and ("reject" in low or "password" in low or "secret" in low):
            return result("failed", REFUSED)
        if status == "reconnecting":
            return result("failed", NO_CONNECTION)
    return result(error=NOTHING)


def _ffprobe(ring: list[bytes], folder: Path) -> dict[int, dict[str, Any]]:
    """{pid: stream} as FFprobe sees the captured stream; empty without FFprobe. The format is forced: the bytes are foreign."""
    path, written = folder / "test.ts", 0
    try:
        with path.open("wb") as handle:
            for data in ring:
                if written >= MAX_PROBE_BYTES:
                    break
                written += handle.write(data)
        done = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mpegts", "-print_format", "json",
             "-show_streams", str(path)], capture_output=True, timeout=10, check=False)
        streams = json.loads(done.stdout or b"{}").get("streams", [])
        return {int(item["id"], 16): item for item in streams if str(item.get("id", "")).startswith("0x")}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def _summary(analyzer: Any, bitrate: int, probed: dict[int, dict[str, Any]]) -> dict[str, Any]:
    video, audio = [], []
    for number in analyzer.pmt_pids.values():
        for stream in (analyzer.pmts.get(number) or {}).get("streams", []):
            found = probed.get(stream["pid"], {})
            codec = (CODECS.get(found.get("codec_name")) or CODECS.get(stream.get("codec"))
                     or str(stream.get("stream_type_name", ""))[:40])
            if stream["kind"] == "video" and len(video) < MAX_VIDEO:
                video.append({"pid": stream["pid"], "codec": codec, "width": found.get("width") or None,
                              "height": found.get("height") or None})
            elif stream["kind"] == "audio" and len(audio) < MAX_AUDIO:
                language = next((item["language"] for d in stream.get("descriptors", []) for item in d.get("languages", [])
                                 if item.get("language")), "")
                audio.append({"pid": stream["pid"], "codec": codec,
                              "language": re.sub(r"[^A-Za-z]", "", str(language))[:3],
                              "channels": found.get("channels") or None})
    profile = ("dvb" if analyzer.si.dvb else "atsc") if analyzer.pat else None   # NIT, EIT or TDT; an SDT alone is not enough
    suggested = None
    if profile:
        expected = round(bitrate, -5)
        suggested = {"expected_bitrate_bps": expected if expected >= 100_000 else 0, "psi_profile": profile}
    return result(receiving=True, bitrate_bps=bitrate, video=video, audio=audio, psi_profile=profile, suggested=suggested)


# ------------------------------------------------------------------------------------------------------------- Docker
def run_isolated(request: dict[str, Any], command: list[str] | None = None, limit: float = HARD_LIMIT_S) -> dict[str, Any]:
    """`listen` in a process group of its own, killed with everything it started. The request goes over stdin, not argv."""
    env = dict(os.environ)
    package_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(p for p in (package_root, env.get("PYTHONPATH")) if p)
    command = command or [sys.executable, "-m", "streamscope.input_test"]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               start_new_session=True, env=env)
    try:
        out, _ = process.communicate(json.dumps(request).encode(), timeout=limit)
        answer = json.loads(out.splitlines()[-1])
        return answer if isinstance(answer, dict) else result("failed", NOT_RUN)
    except subprocess.TimeoutExpired:
        return result("failed", TOO_LONG)
    except (ValueError, IndexError, OSError):
        return result("failed", NOT_RUN)
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.wait()
        for pipe in (process.stdin, process.stdout):
            try:
                pipe.close()
            except OSError:
                pass


class LocalTests:
    """The tests of the single application: at most MAX_TESTS threads, results kept for KEEP_S."""

    def __init__(self, runner: Callable[[dict[str, Any]], dict[str, Any]] = run_isolated) -> None:
        self.runner = runner
        self.lock = threading.Lock()
        self.tests: dict[str, tuple[float, dict[str, Any]]] = {}

    def _forget(self) -> None:
        now = time.monotonic()
        for key, (created, answer) in list(self.tests.items()):
            if answer["state"] != "running" and now - created > KEEP_S:
                del self.tests[key]
        while len(self.tests) > 50:
            done = next(k for k, v in self.tests.items() if v[1]["state"] != "running")
            del self.tests[done]

    def start(self, request: dict[str, Any], streams: list[dict[str, Any]] = ()) -> tuple[int, dict[str, Any]]:
        if port_in_use(request, list(streams)):
            return 400, {"error": "this port is already used by another input"}
        with self.lock:
            self._forget()
            if sum(answer["state"] == "running" for _, answer in self.tests.values()) >= MAX_TESTS:
                return 429, {"error": BUSY_ERROR}
            key, created = secrets.token_hex(4), time.monotonic()
            self.tests[key] = (created, result("running"))

        def run() -> None:
            answer = result("failed", NOT_RUN)
            try:
                answer = self.runner(request)
            finally:
                with self.lock:
                    self.tests[key] = (created, answer)

        threading.Thread(target=run, name=f"input-test-{key}", daemon=True).start()
        return 202, {"id": key}

    def get(self, key: str) -> tuple[int, dict[str, Any]]:
        with self.lock:
            self._forget()
            found = self.tests.get(key)
        return (200, found[1]) if found else (404, {"error": UNKNOWN_ERROR})


LOCAL = LocalTests()


# ------------------------------------------------------------------------------------------------------------- HTTP
def serve(handler: Any, start: Callable[[dict[str, Any]], tuple[int, dict[str, Any]]],
          get: Callable[[str], tuple[int, dict[str, Any]]], method: str, path: str) -> bool:
    """Answer a test request through `handler` (an ApiHandler); False, without reading anything, when `path` is not ours."""
    if path != PATH and not path.startswith(PATH + "/"):
        return False
    key = path[len(PATH) + 1:]
    if method == "GET" and key:
        status, body = get(key)
    elif method == "POST" and path == PATH:
        try:
            length = int(handler.headers.get("Content-Length", "0"))
            if not 0 <= length <= MAX_REQUEST:
                handler.close_connection = True
                raise ValueError("request body too large")
            raw = handler.rfile.read(length)                # read first: the connection stays usable after a refusal
            # a form on another web site cannot send this type without asking first
            if handler.headers.get_content_type() != "application/json":
                raise ValueError("send the input as application/json")
            try:
                data = json.loads(raw or b"{}")
            except ValueError:
                raise ValueError("the request is not JSON") from None
            status, body = start(parse_request(data))
        except ValueError as exc:
            status, body = 400, {"error": str(exc)}
    else:
        handler.close_connection = True
        status, body = 404, {"error": "not found"}
    handler._json(body, status)
    return True


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    return serve(handler, lambda request: LOCAL.start(request, handler.manager.settings.get("streams", [])),
                 LOCAL.get, method, path)


def _child() -> int:
    """`python -m streamscope.input_test`: the request on stdin, the result as the last line of stdout."""
    from .monitor import StreamConfig

    # backstop when the parent is gone: the whole group (receiver tools included) ends itself
    signal.signal(signal.SIGALRM, lambda *_: os.killpg(0, signal.SIGKILL))
    if os.getpid() == os.getpgrp():
        signal.alarm(int(HARD_LIMIT_S))
    request = json.loads(sys.stdin.buffer.read())
    config = StreamConfig(id="input-test", name="Input test", **request)
    sys.stdout.write(json.dumps(listen(config)) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(_child())
