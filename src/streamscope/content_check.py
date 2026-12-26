"""Black, frozen and silent checks (2.4.0, docs/design/product-implementation-plan.md 4.2): one low-priority FFmpeg per opted-in channel.

The receiver only appends its TS data to a bounded queue (`Detector.feed`) and asks for a judgement once a second (`judge`). Starting FFmpeg,
writing to it and reading what it says happen on the detector's own threads, so a slow or dead FFmpeg drops data and never delays reception.
FFmpeg stays in the receiver's process group and reads a pipe, so it ends with the receiver.

The command is the measured one (docs/design/content-check-cost.md): key frames only, one thread, `nice`, freeze level -50 dB. blackdetect
only reports black when it ends, so the duration of a black picture is timed here from its `black_start` metadata. A case that cannot be
checked is `unavailable` with a reason ("not checked"), never `ok`.

Settings, `channel_settings.content`:

    {"v":1,"enabled":bool,"black_s":10,"frozen_s":10,"silent_s":10,
     "quiet":[{"checks":["black","frozen","silent"],"days":[1..7, Monday=1],"from":"HH:MM","to":"HH:MM"}]}

A duration of 0 switches that check off. A quiet time whose `to` is before `from` runs past midnight. Times are those of the installation.

State, `item["content"]`: {"v":1,"state":"off|ok|fault|unavailable","black_since","frozen_since","silent_since","reason","cpu_percent"}.
"""
from __future__ import annotations

import collections
import datetime
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo

CHECKS = ("black", "frozen", "silent")
DURATIONS = {check: f"{check}_s" for check in CHECKS}
DEFAULT_S, MIN_S, MAX_S = 10, 5, 3600
MAX_QUIET = 8
DEFAULT_LIMIT = 4                   # trial: channels checked at once (an installation setting)

# code -> priority of its alarm record; the same priorities as notify.ALARMS
CODES = {"black": ("BLACK_PICTURE", 1, "Black picture"), "frozen": ("FROZEN_PICTURE", 1, "Frozen picture"),
         "silent": ("SILENT_AUDIO", 1, "No sound")}
UNAVAILABLE = ("CONTENT_CHECK_UNAVAILABLE", 3)
ALARM_CODES = frozenset([code for code, _, _ in CODES.values()] + [UNAVAILABLE[0]])

QUEUE_BYTES = 8 * 1024 * 1024       # about 3 s at 20 Mb/s; more than this is dropped
UNAVAILABLE_AFTER_S = 60.0          # CONTENT_CHECK_UNAVAILABLE only after this long (a start takes about 20 s)
WARMUP_EXTRA_S = 5.0                # "ok" is said only after the longest duration plus this
NO_PICTURE_S = 30.0                 # without any decoded picture for this long, the codec cannot be checked
LAG_HOLD_S = 10.0                   # after dropped data nothing is judged for this long
LAG_KILL_S = 15.0                   # FFmpeg that keeps lagging is started again
STALL_S = 10.0                      # FFmpeg that is fed and reports no progress this long is started again
START_STALL_S = 30.0                # the same before its first report: it first has to read the stream tables and some stream
ANSWER_LATE_S = 3.0                 # progress overdue: nothing is concluded from missing pictures
FED_S = 3.0                         # "being fed": data arrived this recently
OOM_SCORE = 500                     # if the memory runs out, the check goes first, not the receiver

NO_SIGNAL = "no signal"
STARTING = "the check is starting"
CRASHED = "the checker stopped unexpectedly and is started again"
LAGGING = "the check cannot keep up with the stream"
NOT_ANSWERING = "the checker is not responding"
HUNG = "the checker stopped responding and is started again"

_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_SILENCE = re.compile(r"^\[(?:Parsed_)?silencedetect[^\]]*@ ([0-9a-fx]+)\] silence_(start|end):")
_METADATA = re.compile(r"^\[Parsed_metadata[^\]]*\] lavfi\.(black_start|black_end|freezedetect\.freeze_start|freezedetect\.freeze_end)=")


# ---------------------------------------------------------------- settings
def clean(value: Any) -> dict[str, Any]:
    """The `content` settings with every key, or ValueError (the text never repeats a value)."""
    if not isinstance(value, dict) or set(value) - {"v", "enabled", "quiet", *DURATIONS.values()}:
        raise ValueError("content must be an object with enabled, black_s, frozen_s, silent_s and quiet")
    if value.get("v", 1) != 1 or not isinstance(value.get("enabled", False), bool):
        raise ValueError("content: unsupported version or enabled is not true or false")
    out: dict[str, Any] = {"v": 1, "enabled": value.get("enabled", False)}
    for check, key in DURATIONS.items():
        seconds = value.get(key, DEFAULT_S)
        if type(seconds) is not int or not (seconds == 0 or MIN_S <= seconds <= MAX_S):
            raise ValueError(f"content: {key} is 0 (off) or {MIN_S} to {MAX_S} seconds")
        out[key] = seconds
    if out["enabled"] and not any(out[key] for key in DURATIONS.values()):
        raise ValueError("content: choose at least one check")
    quiet = value.get("quiet", [])
    if not isinstance(quiet, list) or len(quiet) > MAX_QUIET:
        raise ValueError(f"content: quiet is a list of at most {MAX_QUIET} times")
    out["quiet"] = [_quiet(item) for item in quiet]
    return out


def _quiet(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict) or set(item) != {"checks", "days", "from", "to"}:
        raise ValueError("content: a quiet time has checks, days, from and to")
    checks, days = item["checks"], item["days"]
    if not isinstance(checks, list) or not checks or any(c not in CHECKS for c in checks):
        raise ValueError(f"content: the checks of a quiet time are any of {', '.join(CHECKS)}")
    if not isinstance(days, list) or not days or any(type(d) is not int or not 1 <= d <= 7 for d in days):
        raise ValueError("content: the days of a quiet time are 1 (Monday) to 7")
    for key in ("from", "to"):
        if not isinstance(item[key], str) or not _TIME.match(item[key]):
            raise ValueError("content: quiet times are HH:MM")
    if item["from"] == item["to"]:
        raise ValueError("content: a quiet time needs two different times")
    return {"checks": [c for c in CHECKS if c in checks], "days": sorted(set(days)), "from": item["from"], "to": item["to"]}


def settings_of(value: Any) -> dict[str, Any]:
    """`clean`, but off for a missing or unreadable document (edited by hand, or written by a newer version)."""
    try:
        return clean(value)
    except ValueError:
        return clean({})


def worker_settings(value: Any, zone: str, blocked: str | None = None) -> dict[str, Any]:
    """What a receiver gets: the settings, the installation's time zone and why it may not run now (None: it may)."""
    out = settings_of(value)
    return {**out, "tz": zone, "blocked": blocked if out["enabled"] else None}


def limit_reason(limit: int) -> str:
    return f"the trial checks at most {limit} channels at once"


def admit(wanting: list[str], running: set[str], limit: int) -> set[str]:
    """The channels that are checked: those already checked keep their place, then in the given order."""
    return set(sorted(wanting, key=lambda channel: channel not in running)[:max(limit, 0)])


def quiet_now(quiet: list[dict[str, Any]], check: str, when: datetime.datetime) -> bool:
    day, clock = when.isoweekday(), when.strftime("%H:%M")
    yesterday = 7 if day == 1 else day - 1
    for item in quiet:
        if check not in item["checks"]:
            continue
        start, end = item["from"], item["to"]
        if start < end:
            if day in item["days"] and start <= clock < end:
                return True
        elif (day in item["days"] and clock >= start) or (yesterday in item["days"] and clock < end):
            return True
    return False


def off_state() -> dict[str, Any]:
    return state_of("off")


def state_of(state: str, reason: str = "", cpu: float | None = None, since: dict[str, float] | None = None) -> dict[str, Any]:
    since = since or {}
    return {"v": 1, "state": state, **{f"{c}_since": since.get(c) for c in CHECKS}, "reason": reason, "cpu_percent": cpu}


# ---------------------------------------------------------------- FFmpeg
def command(video: dict[str, int] | None, silent_s: int) -> list[str]:
    """The measured command. `video` = {"black_s", "frozen_s"} (0: off) or None; `silent_s` 0: the sound is not decoded."""
    args = ["ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info", "-progress", "pipe:1", "-stats_period", "0.5",
            "-threads", "1"]
    if video:
        args += ["-skip_frame:v", "nokey"]
    args += ["-i", "pipe:0", "-filter_threads", "1"]
    if video:
        filters = ["scale=320:-2:flags=fast_bilinear",
                   # also with the black check off: a black picture must not be reported as frozen
                   f"blackdetect=d={video['black_s'] or DEFAULT_S}:pix_th=0.10"]
        if video["frozen_s"]:
            filters.append(f"freezedetect=n=-50dB:d={video['frozen_s']}")
        args += ["-map", "0:v:0", "-vf", ",".join(filters + ["metadata=mode=print"])]
    if silent_s:
        args += ["-map", "0:a?", "-af", f"silencedetect=n=-60dB:d={silent_s}"]
    args += ["-f", "null", "-"]
    nice = shutil.which("nice")
    return [nice, "-n", "10", *args] if nice else args


class Run:
    """One FFmpeg process and what it has said."""

    def __init__(self, key: tuple, args: list[str], clock: Callable[[], float]) -> None:
        self.key, self.clock = key, clock
        self.process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        try:
            with open(f"/proc/{self.process.pid}/oom_score_adj", "w") as handle:
                handle.write(str(OOM_SCORE))
        except OSError:
            pass
        self.started = clock()
        self.answered = False                       # it has reported progress at least once
        self.waiting: float | None = None           # since when it has had data without reporting
        self.writing_since: float | None = None     # a write it has not taken yet
        self.hung = False
        self.lock = threading.Lock()
        self.black_from: float | None = None
        self.frozen_from: float | None = None
        self.silent: dict[str, float] = {}          # filter address -> time its track went silent
        self.tracks = 0                             # sound tracks FFmpeg decodes
        self.output = False                         # its report has reached the output streams
        self.frames = 0
        self.picture_at: list[float] = []           # when the last pictures came out (a few)
        self.threads = [threading.Thread(target=self._read, args=(pipe, line), name="content-read", daemon=True)
                        for pipe, line in ((self.process.stderr, self._log_line), (self.process.stdout, self._progress_line))]
        for thread in self.threads:
            thread.start()

    def _read(self, pipe: Any, line: Callable[[str], None]) -> None:
        rest = b""
        try:
            while chunk := pipe.read(65536):
                *lines, rest = (rest + chunk).split(b"\n")
                rest = rest[-4096:]
                for item in lines:
                    line(item.decode("utf-8", "replace").rstrip("\r"))
        except (OSError, ValueError):
            pass

    def _progress_line(self, line: str) -> None:
        self.answered, self.waiting = True, None    # any line of the report, with or without pictures
        if not line.startswith("frame="):
            return
        try:
            frames = int(line[6:])
        except ValueError:
            return
        with self.lock:
            if self.key[0] and frames > self.frames:
                self.frames = frames
                self.picture_at = (self.picture_at + [self.clock()])[-4:]

    def _log_line(self, line: str) -> None:
        now = self.clock()
        if line.startswith("Output #0"):
            self.output = True
        elif self.output and line.startswith("  Stream #0:") and ": Audio: pcm_" in line:
            with self.lock:
                self.tracks += 1
        elif found := _SILENCE.match(line):
            with self.lock:
                if found[2] == "start":
                    # reported once the duration has passed
                    self.silent[found[1]] = now - self.key[1]
                else:
                    self.silent.pop(found[1], None)
        elif found := _METADATA.match(line):
            with self.lock:
                if found[1] == "black_start":
                    self.black_from = self.black_from or now
                elif found[1] == "black_end":
                    self.black_from = None
                elif found[1].endswith("freeze_start"):
                    self.frozen_from = self.frozen_from or now - self.key[0][1]
                else:
                    self.frozen_from = None

    def write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            self.writing_since = self.clock()
            view = view[self.process.stdin.write(view) or 0:]
        self.writing_since = None

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()

    def close(self) -> None:
        self.kill()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
            try:
                pipe.close()
            except OSError:
                pass


class Detector:
    """The checks of one channel. `feed` and `judge` are for the receive loop and never wait for FFmpeg."""

    def __init__(self, settings: dict[str, Any], clock: Callable[[], float] = time.time,
                 build: Callable[[dict[str, int] | None, int], list[str]] = command) -> None:
        self.clock, self.build = clock, build
        self.lock = threading.Lock()
        self.queue: collections.deque[bytes] = collections.deque()
        self.queued = 0
        self.dropped_at = 0.0
        self.fed_at = 0.0
        self.lag_since: float | None = None
        self.wanted: tuple | None = None          # ((black_s, frozen_s) or None, silent_s, stream signature)
        self.run: Run | None = None
        self.crashes = 0
        self.crashed_at: float | None = None      # set until a new process has warmed up
        self.crash_reason = CRASHED
        self.retry_at = 0.0
        self.closed = threading.Event()
        self.wake = threading.Event()
        self.thread: threading.Thread | None = None
        self.held: dict[str, float] = {}          # check -> last second of a quiet time
        self.unavailable_since: float | None = None
        self.cpu: float | None = None
        self.cpu_sample: tuple[int, float, float] | None = None
        self.settings: dict[str, Any] = {}
        self.state = off_state()
        self.configure(settings)

    # ------------------------------------------------------------ settings
    def configure(self, settings: dict[str, Any]) -> None:
        with self.lock:
            if settings == self.settings:
                return
            self.settings = dict(settings)
            try:
                self.zone = ZoneInfo(settings.get("tz") or "UTC")
            except (KeyError, ValueError, OSError):
                self.zone = ZoneInfo("UTC")
            self.held = {}
            self.unavailable_since = None
            self.state = self._idle_state()
        if not self.on:
            self._want(None)

    @property
    def on(self) -> bool:
        return bool(self.settings.get("enabled")) and not self.settings.get("blocked")

    def _idle_state(self) -> dict[str, Any]:
        """The state before the next judgement."""
        if not self.settings.get("enabled"):
            return off_state()
        return state_of("unavailable", self.settings.get("blocked") or STARTING)

    def snapshot(self) -> dict[str, Any]:
        return dict(self.state)

    # ------------------------------------------------------------ data
    def feed(self, data: bytes) -> None:
        if self.wanted is None:
            return
        with self.lock:
            now = self.fed_at = self.clock()
            run = self.run
            if run is not None and run.waiting is None:
                run.waiting = now
            if self.queued + len(data) > QUEUE_BYTES:
                self.dropped_at = now
                return
            self.queue.append(data)
            self.queued += len(data)
        self.wake.set()

    def restart(self) -> None:
        """The stream broke off (reconnect, no signal): what FFmpeg knows about it is over."""
        self._want(None)

    def _want(self, key: tuple | None) -> None:
        with self.lock:
            if key == self.wanted:
                return
            self.wanted = key
            self.queue.clear()
            self.queued = 0
        if key is not None and self.thread is None and not self.closed.is_set():
            self.thread = threading.Thread(target=self._supervise, name="content-check", daemon=True)
            self.thread.start()
        run = self.run
        if run is not None and run.key != key:
            run.kill()                              # unblocks a writer that waits for this process
        self.wake.set()

    def _supervise(self) -> None:
        while not self.closed.is_set():
            run, key = self.run, self.wanted
            if run is not None and (run.key != key or run.process.poll() is not None):
                if run.key == key:                  # it ended by itself
                    self._crashed(run)
                run.close()
                self.run = run = None
            if key is None:
                self.wake.wait(0.5)
                self.wake.clear()
                continue
            if run is None:
                if self.clock() < self.retry_at:
                    self.wake.wait(0.2)
                    self.wake.clear()
                    continue
                video = dict(zip(("black_s", "frozen_s"), key[0])) if key[0] else None
                try:
                    self.run = run = Run(key, self.build(video, key[1]), self.clock)
                except (OSError, ValueError):
                    self._crashed(None)
                    continue
            with self.lock:
                data = b"".join(self.queue)
                self.queue.clear()
                self.queued = 0
            if not data:
                self.wake.wait(0.1)
                self.wake.clear()
                continue
            if run.waiting is None:
                run.waiting = self.clock()
            try:
                run.write(data)
            except (OSError, ValueError):
                if run.key == self.wanted and not self.closed.is_set():
                    self._crashed(run)
                run.close()
                self.run = None
        if self.run is not None:
            self.run.close()
            self.run = None

    def _crashed(self, run: Run | None) -> None:
        now = self.clock()
        self.crashes = 1 if run is not None and now - run.started > 60 else self.crashes + 1
        self.crashed_at = now
        self.crash_reason = HUNG if run is not None and run.hung else CRASHED
        self.retry_at = now + min(2 ** self.crashes, 60)

    def close(self) -> None:
        self.closed.set()
        self._want(None)
        run = self.run
        if run is not None:
            run.kill()
        if self.thread is not None:
            self.thread.join(timeout=6)

    # ------------------------------------------------------------ judgement, once a second
    def judge(self, info: dict[str, Any]) -> list[tuple[str, int, str]]:
        """`info`: {"signal", "tables", "programs", "encrypted", "video", "audio", "signature"} of this second.
        Returns the alarms of this second as (code, priority, message); `snapshot()` has the state."""
        now = self.clock()
        settings = self.settings
        if not settings.get("enabled"):
            self.state, self.unavailable_since = off_state(), None
            return []
        reason = settings.get("blocked") or self._obstacle(info)
        video = audio = False
        partial = ""
        if not reason:
            video_on = bool(settings["black_s"] or settings["frozen_s"])
            video = video_on and bool(info.get("video"))
            audio = bool(settings["silent_s"]) and bool(info.get("audio"))
            if video_on and not video:
                partial = "there is no picture stream"
            elif settings["silent_s"] and not audio:
                partial = "there is no sound track"
        if video or audio:
            self._want(((settings["black_s"], settings["frozen_s"]) if video else None,
                        settings["silent_s"] if audio else 0, info.get("signature")))
        else:
            self._want(None)
            reason = reason or partial
        found: dict[str, float] = {}
        if not reason:
            found, reason = self._read_run(now, video, audio)
        since = self._due(now, found)
        reason = reason or partial
        state = "fault" if since else "unavailable" if reason else "ok"
        self.state = state_of(state, "" if state == "ok" else reason, self.cpu if self.run is not None else None, since)
        alarms = []
        for check, started in since.items():
            code, priority, name = CODES[check]
            alarms.append((code, priority, f"{name} for {int(now - started)} s"))
        if reason and reason != NO_SIGNAL:
            self.unavailable_since = self.unavailable_since or now
            if now - self.unavailable_since >= UNAVAILABLE_AFTER_S:
                alarms.append((*UNAVAILABLE, f"Content not checked: {reason}"))
        else:
            self.unavailable_since = None
        return alarms

    @staticmethod
    def _obstacle(info: dict[str, Any]) -> str:
        if not info.get("signal"):
            return NO_SIGNAL
        if info.get("programs", 0) > 1:
            return "the stream carries more than one program"
        if not info.get("tables"):
            return "the stream tables (PAT, PMT) have not been received"
        if info.get("encrypted"):
            return "the stream is encrypted"
        return ""

    def _read_run(self, now: float, video: bool, audio: bool) -> tuple[dict[str, float], str]:
        """(conditions seen by FFmpeg as check -> since, why they cannot be trusted or are not complete)."""
        run = self.run
        quiet = 0.0                                 # how long it has neither reported nor taken its data
        if run is not None:
            quiet = max([now - t for t in (run.waiting, run.writing_since) if t is not None] or [0.0])
        if (run is not None and run.key == self.wanted and now - self.fed_at < FED_S
                and quiet >= (STALL_S if run.answered else START_STALL_S)):
            run.hung = True                         # not slow but stuck: do not wait for the queue to overflow
            run.kill()
            return {}, HUNG
        if now - self.dropped_at < LAG_HOLD_S:
            self.lag_since = self.lag_since or now
            if now - self.lag_since >= LAG_KILL_S and self.run is not None:
                self.lag_since = None
                self.run.kill()
            return {}, LAGGING
        self.lag_since = None
        if run is None or run.key != self.wanted or run.process.poll() is not None:
            return {}, self.crash_reason if self.crashed_at else STARTING
        self._sample_cpu(run, now)
        settings, reason = self.settings, ""
        age = now - run.started
        warm = max([settings[DURATIONS[c]] for c in CHECKS if (audio if c == "silent" else video)] or [0]) + WARMUP_EXTRA_S
        found: dict[str, float] = {}
        with run.lock:
            if video:
                apart = min(s for s in (settings["black_s"], settings["frozen_s"]) if s) / 2
                gaps = [b - a for a, b in zip(run.picture_at, run.picture_at[1:])]
                if run.picture_at:
                    gaps.append(now - run.picture_at[-1])
                if run.answered and quiet >= ANSWER_LATE_S:
                    reason = NOT_ANSWERING          # the missing pictures say nothing about the stream
                elif not run.frames:
                    reason = "no picture can be decoded" if age >= NO_PICTURE_S else STARTING
                elif gaps and max(gaps) > apart + 1:
                    reason = (f"too few key frames: they are about {max(gaps):.0f} s apart, this check needs one at least every "
                              f"{apart:.0f} s")
                else:
                    if settings["black_s"] and run.black_from:
                        found["black"] = run.black_from
                    if settings["frozen_s"] and run.frozen_from and not (settings["black_s"] and run.black_from):
                        found["frozen"] = run.frozen_from
                    if age < warm or run.frames < 3:
                        reason = STARTING
            if audio:
                if run.tracks and len(run.silent) >= run.tracks:
                    found["silent"] = max(run.silent.values())
                if age < warm or not run.tracks:
                    reason = reason or (STARTING if age < NO_PICTURE_S else "no sound can be decoded")
        if not reason:
            self.crashed_at = None
        return found, reason

    def _due(self, now: float, found: dict[str, float]) -> dict[str, float]:
        """Conditions that have lasted their duration outside quiet times, as check -> since."""
        when = datetime.datetime.fromtimestamp(now, self.zone)
        out = {}
        for check in CHECKS:
            if quiet_now(self.settings.get("quiet") or [], check, when):
                self.held[check] = now
            elif check in found:
                since = max(found[check], self.held.get(check, 0.0))
                if now - since >= self.settings[DURATIONS[check]]:
                    out[check] = round(since, 3)
        return out

    def _sample_cpu(self, run: Run, now: float) -> None:
        """Share of one processor core used by this FFmpeg, over about 10 s."""
        sample = self.cpu_sample
        if sample and sample[0] == run.process.pid and now - sample[2] < 10:
            return
        try:
            import psutil

            times = psutil.Process(run.process.pid).cpu_times()
        except Exception:  # noqa: BLE001 - the figure is extra; the checks go on without it
            return
        used = times.user + times.system
        if sample and sample[0] == run.process.pid:
            self.cpu = round(100 * (used - sample[1]) / (now - sample[2]), 1)
        else:
            self.cpu = None
        self.cpu_sample = (run.process.pid, used, now)
