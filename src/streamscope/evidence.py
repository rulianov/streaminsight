"""Evidence packages (2.3.0, package 3C, docs/design/product-suggestions.md D5): the last minute of a channel as one zip.

    summary.txt     what happened, in plain words, and what could not be recorded
    report.html     technical report (opens offline)
    stream.ts       the received stream (rolling buffer)
    picture.jpg     the last picture
    timeline.json   one row per second and the alarm episodes
    analysis.json   the full analysis of the stream file

GET    /api/evidence[?stream_id=]     {"v":1,"packages":[...]}
POST   /api/evidence {"stream_id"}    202 {"id"}; 400 when there is nothing to record; 404 unknown input
GET    /api/evidence/{id}             one entry of the list
GET    /api/evidence/{id}/download    the zip
PUT    /api/evidence/{id} {"pinned"}  a pinned package is never removed to make room
DELETE /api/evidence/{id}
GET/PUT /api/evidence/settings        {"v":1,"automatic":false}: save when a channel goes Down, at most once per channel and hour

Where the data comes from is a `Source`: ManagerSource here (the single application); media-batch has its own over the services.
Everything else is shared. No channel settings are read, so no contacts can get into a package; addresses with a protocol,
passphrases and e-mail addresses are removed from all texts.
"""
from __future__ import annotations

import base64
import html
import json
import os
import re
import shutil
import threading
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import unquote

from . import alarm_catalog, tr101290

try:
    import fcntl
except ImportError:  # pragma: no cover (Windows)
    fcntl = None  # type: ignore[assignment]

PREFIX = "/api/evidence"
WINDOW_S = 60
MAX_PACKAGES = 20
MAX_TOTAL_BYTES = 10 * 1024 ** 3
MAX_STREAM_BYTES = 2 * 1024 ** 3       # one stream file; a longer buffer keeps its newest part
MIN_FREE_BYTES = 1 << 30
MAX_RUNNING = 2
STALE_RUNNING_S = 900                   # a build without a step for this long was lost with its process
AUTO_EVERY_S = 3600
AUTO_POLL_S = 5.0
ID_RE = re.compile(r"[0-9a-f]{8}")
PUBLIC_KEYS = ("id", "stream_id", "created", "state", "pinned", "automatic", "size_bytes", "cause", "sentence", "error")
NOTHING = "nothing was received in the last 60 seconds"
TS = 188
FSYNC_EVERY = 128 << 20                # keeps dirty pages on a network volume small (a container counts them as memory)

_SECRETS = (
    (re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s\"'<>]+"), "<address>"),
    (re.compile(r"(?i)\b(passphrase|secret|password|token)=[^&\s\"']+"), r"\1=<removed>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<removed>"),
)


class UnknownInput(Exception):
    pass


class UnknownPackage(Exception):
    pass


class Source:
    """What a package is made of. Every method but `item` may raise; the package then says what is missing."""

    def item(self, stream_id: str) -> dict[str, Any] | None:
        """The /api/status item of the channel (with `channel`); None for an unknown input."""
        raise NotImplementedError

    def down_channels(self) -> list[dict[str, Any]]:
        """The status items of the channels that are Down (for automatic saving)."""
        raise NotImplementedError

    def snapshot(self, stream_id: str, since: float) -> Path | None:
        """A file with the rolling buffer, at least from `since`; None when the input keeps none."""
        raise NotImplementedError

    def discard(self, path: Path) -> None:
        path.unlink(missing_ok=True)

    def thumbnail(self, stream_id: str) -> tuple[bytes, float | None] | None:
        """(JPEG, its age in seconds) of the last picture."""
        raise NotImplementedError

    def analyze(self, snapshot: Path, trimmed: Path) -> dict[str, Any]:
        raise NotImplementedError

    def series(self, stream_id: str, since: float, until: float) -> list[dict[str, Any]]:
        raise NotImplementedError

    def events(self, stream_id: str, since: float, until: float) -> list[dict[str, Any]]:
        """Alarm episodes (/api/alarms/episodes rows)."""
        raise NotImplementedError


# ------------------------------------------------------------------ helpers
def scrub(value: Any, replace: tuple[tuple[str, str], ...] = ()) -> Any:
    if isinstance(value, str):
        for old, new in replace:
            value = value.replace(old, new)
        for pattern, new in _SECRETS:
            value = pattern.sub(new, value)
        return value
    if isinstance(value, dict):
        return {key: scrub(item, replace) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(item, replace) for item in value]
    return value


def _copy(src: Any, dst: Any, handle: Any) -> None:
    """Copy `src` to `dst`; `handle` is the file behind `dst`."""
    pending = 0
    while chunk := src.read(1 << 20):
        dst.write(chunk)
        pending += len(chunk)
        if pending >= FSYNC_EVERY:
            handle.flush()
            os.fsync(handle.fileno())
            pending = 0


def _pcrs(path: Path) -> Iterator[tuple[int, float]]:
    """(file offset, PCR in seconds) of the first PID that carries a PCR."""
    main, offset = None, 0
    with path.open("rb") as handle:
        while chunk := handle.read(TS * 4096):
            for i in range(0, len(chunk) - TS + 1, TS):
                if chunk[i] != 0x47 or not chunk[i + 3] & 0x20 or chunk[i + 4] < 7 or not chunk[i + 5] & 0x10:
                    continue
                pid = (chunk[i + 1] & 0x1F) << 8 | chunk[i + 2]
                if main is None:
                    main = pid
                if pid == main:
                    yield offset + i, (int.from_bytes(chunk[i + 6:i + 11], "big") >> 7) / 90000
            offset += len(chunk)


def keep_tail(source: Path, target: Path, seconds: float, max_bytes: int = MAX_STREAM_BYTES) -> float | None:
    """Copy the newest `seconds` of a TS file (by its clock) to `target`; returns the seconds kept, None without a clock."""
    points: list[tuple[int, float]] = []
    total, last = 0.0, None
    for offset, pcr in _pcrs(source):
        if last is not None and 0 < pcr - last < 10:       # a jump or wrap adds nothing
            total += pcr - last
        last = pcr
        points.append((offset, total))
    size = source.stat().st_size
    start, kept = 0, total if len(points) > 1 else None
    if kept is not None and total > seconds + 0.5:
        start, at = next((o, t) for o, t in points if total - t <= seconds)
        kept = total - at
    if size - start > max_bytes:
        start = size - max_bytes // TS * TS
        kept = next((total - t for o, t in points if o >= start), None) if kept is not None else None
    with source.open("rb") as src, target.open("wb") as dst:
        src.seek(start)
        _copy(src, dst, dst)
    return kept


def _utc(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(t))


def _size(n: float) -> str:
    return f"{n / 1e6:.1f} MB" if n >= 1e5 else f"{n / 1e3:.0f} kB"


def _variant(cause: str) -> str | None:
    return {"NO_AUDIO": "audio", "NO_VIDEO": "video"}.get(cause)


# ------------------------------------------------------------------ texts
STATE_WORDS = {"ok": "OK", "degraded": "Degraded", "down": "Down", "not_monitored": "Not monitored"}


def summary_text(doc: dict[str, Any]) -> str:
    channel = doc["channel"]
    lines = [f"Evidence package: {doc['name']}", f"Saved: {_utc(doc['created'])} "
             f"({'automatically, the channel went Down' if doc['automatic'] else 'on request'})",
             f"State at that moment: {STATE_WORDS.get(channel.get('state'), 'unknown')}. {channel.get('sentence', '')}".rstrip(),
             "", f"Alarms in the {WINDOW_S} seconds before"]
    events = doc["events"]
    if events is None:
        lines.append("The alarm history could not be read.")
    elif not events:
        lines.append("None.")
    for event in events or []:
        entry = alarm_catalog.entry(event.get("code", ""), _variant(channel.get("cause", ""))) or {}
        pid = f", PID {event['pid']}" if event.get("pid") is not None else ""
        lines.append(f"- {entry.get('name', event.get('code'))}{pid}: from {_utc(event.get('start', doc['created']))}, "
                     f"{'still active' if event.get('active') else 'ended'}")
        for label, key in (("What it means", "plain"), ("Probable cause", "cause"), ("First step", "first_step")):
            if entry.get(key):
                lines.append(f"    {label}: {entry[key]}")
        if entry.get("tell"):
            lines.append(f"    Tell: {alarm_catalog.role_name(entry['tell'])}")
    lines += ["", "In this package"] + [f"- {name}: {what}" for name, what in doc["contents"]]
    if doc["missing"]:
        lines += ["", "Not recorded"] + [f"- {text}" for text in doc["missing"]]
    return "\n".join(lines) + "\n"


def report_html(doc: dict[str, Any], analysis: dict[str, Any] | None, picture: bytes | None) -> str:
    e = lambda value: html.escape("" if value is None else str(value))

    def table(head: list[str], rows: list[list[Any]]) -> str:
        return ("<table><tr>" + "".join(f"<th>{e(h)}</th>" for h in head) + "</tr>"
                + "".join("<tr>" + "".join(f"<td>{e(c)}</td>" for c in row) + "</tr>" for row in rows) + "</table>")

    out = ["<!doctype html><html lang=\"en\"><meta charset=\"utf-8\">",
           "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'; img-src data:\">",
           f"<title>Evidence: {e(doc['name'])}</title><style>body{{font:14px sans-serif;margin:24px}}"
           "table{border-collapse:collapse}td,th{border:1px solid #999;padding:3px 8px;text-align:left}img{max-width:640px}"
           "pre{white-space:pre-wrap}</style>", f"<h1>Technical report: {e(doc['name'])}</h1>",
           f"<pre>{e(summary_text(doc))}</pre>"]
    if picture:
        out.append("<h2>Last picture</h2><img alt=\"last picture\" src=\"data:image/jpeg;base64,"
                   + base64.b64encode(picture).decode() + "\">")
    if doc["events"]:
        out.append("<h2>Alarm messages</h2>" + table(["Code", "PID", "Records", "Last message"],
                   [[v.get("code"), v.get("pid"), v.get("records"), v.get("last_message")] for v in doc["events"]]))
    if analysis:
        duration, rate = analysis.get("duration_s"), analysis.get("ts_bitrate_bps")
        out.append("<h2>Stream analysis</h2>" + table(["Item", "Value"], [
            ["Duration (s)", None if duration is None else round(duration, 1)],
            ["Stream bitrate (Mb/s)", None if not rate else round(rate / 1e6, 3)],
            ["Largest PCR interval (ms)", analysis.get("pcr_interval_max_ms")]]))
        out.append("<h2>PIDs</h2>" + table(["PID", "Content", "Kind", "Bitrate (b/s)", "Continuity errors", "Scrambled"],
                   [[p.get(k) for k in ("pid", "name", "kind", "bitrate_bps", "cc_errors", "scrambled_packets")]
                    for p in (analysis.get("pids") or [])[:200]]))
        found = (analysis.get("alarms") or [])[:200]
        out.append("<h2>Problems found in the stream file</h2>" + (table(
            ["Group", "No.", "Code", "PID", "Message"],
            [[tr101290.label(a.get("code")), tr101290.number(a.get("code")) or "", *[a.get(k) for k in ("code", "pid", "message")]]
             for a in found])
            if found else "<p>None.</p>"))
    return "".join(out) + "</html>"


# ------------------------------------------------------------------ packages
class Evidence:
    """The packages in one folder (evidence-<id>.zip and <id>.json), bounded in number and size."""

    def __init__(self, root: str | Path, source: Source, max_packages: int = MAX_PACKAGES,
                 max_bytes: int = MAX_TOTAL_BYTES, min_free: int = MIN_FREE_BYTES, inline: bool = False) -> None:
        self.root, self.source = Path(root), source
        self.max_packages, self.max_bytes, self.min_free, self.inline = max_packages, max_bytes, min_free, inline
        self._lock = threading.RLock()
        self._held = False
        self._watcher: threading.Thread | None = None

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Also across processes: two media-batch replicas share the folder. May be entered again by the same thread."""
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            if self._held:
                yield
                return
            with (self.root / ".lock").open("a+") as handle:
                if fcntl is not None:
                    fcntl.flock(handle, fcntl.LOCK_EX)
                self._held = True
                try:
                    yield
                finally:
                    self._held = False
                    if fcntl is not None:
                        fcntl.flock(handle, fcntl.LOCK_UN)

    # -------------------------------------------------------------- files
    def archive(self, package: str) -> Path:
        return self.root / f"evidence-{package}.zip"

    def _write(self, name: str, data: Any) -> None:
        tmp = self.root / f".{name}.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(self.root / name)

    def _read(self, name: str, default: Any) -> Any:
        try:
            return json.loads((self.root / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default

    def _save(self, meta: dict[str, Any]) -> None:
        meta["updated"] = time.time()
        self._write(f"{meta['id']}.json", meta)

    def _all(self) -> list[dict[str, Any]]:
        out = []
        for path in self.root.glob("*.json"):
            if ID_RE.fullmatch(path.stem):
                meta = self._read(path.name, None)
                if meta:
                    if meta["state"] == "running" and time.time() - meta.get("updated", 0) > STALE_RUNNING_S:
                        meta.update(state="failed", error="saving was interrupted")
                    out.append(meta)
        return sorted(out, key=lambda m: (m["created"], m["id"]))

    def _meta(self, package: str) -> dict[str, Any]:
        """Only an id of our own form reaches the file system."""
        if ID_RE.fullmatch(package):
            found = next((m for m in self._all() if m["id"] == package), None)
            if found:
                return found
        raise UnknownPackage(package)

    def _remove(self, package: str) -> None:
        self.archive(package).unlink(missing_ok=True)
        (self.root / f"{package}.json").unlink(missing_ok=True)
        shutil.rmtree(self.root / f".work-{package}", ignore_errors=True)

    def prune(self, spare: int = 0, keep: str = "") -> int:
        """Remove the oldest packages that are not pinned until the limits hold (with room for `spare` more)."""
        with self.locked():
            items = self._all()
            count, size = len(items), sum(m.get("size_bytes", 0) for m in items)
            for meta in items:
                if count + spare <= self.max_packages and size <= self.max_bytes:
                    break
                if meta["pinned"] or meta["state"] == "running" or meta["id"] == keep:
                    continue
                self._remove(meta["id"])
                count, size = count - 1, size - meta.get("size_bytes", 0)
            return count

    def recover(self) -> None:
        """A single process owns the folder (the Docker application): nothing is still running after its start."""
        with self.locked():
            for meta in self._all():
                if meta["state"] == "running":
                    meta.update(state="failed", error="saving was interrupted")
                    self._save(meta)
                    shutil.rmtree(self.root / f".work-{meta['id']}", ignore_errors=True)

    # -------------------------------------------------------------- API
    def list(self, stream_id: str | None = None) -> dict[str, Any]:
        with self.locked():
            return {"v": 1, "packages": [{k: m.get(k) for k in PUBLIC_KEYS} for m in self._all()
                                         if not stream_id or m["stream_id"] == stream_id]}

    def get(self, package: str) -> dict[str, Any]:
        with self.locked():
            meta = self._meta(package)
        return {k: meta.get(k) for k in PUBLIC_KEYS}

    def pin(self, package: str, pinned: bool) -> dict[str, Any]:
        with self.locked():
            meta = self._meta(package)
            meta["pinned"] = pinned
            self._save(meta)
        return {k: meta.get(k) for k in PUBLIC_KEYS}

    def delete(self, package: str) -> None:
        with self.locked():
            if self._meta(package)["state"] == "running":
                raise ValueError("the package is still being saved")
            self._remove(package)

    def settings(self) -> dict[str, Any]:
        return {"v": 1, "automatic": self._read("settings.json", {}).get("automatic") is True}

    def set_settings(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, dict) or type(data.get("automatic")) is not bool:
            raise ValueError("automatic must be true or false")
        with self.locked():
            self._write("settings.json", {"v": 1, "automatic": data["automatic"]})
        return self.settings()

    def create(self, stream_id: str, automatic: bool = False, now: float | None = None) -> str:
        now = time.time() if now is None else now
        item = self.source.item(stream_id)
        if item is None:
            raise UnknownInput(stream_id)
        channel = item.get("channel") or {}
        last = item.get("last_packet_at")
        received = bool(last) and now - last < WINDOW_S
        if not received and channel.get("state") not in ("down", "degraded"):
            raise ValueError(NOTHING)
        with self.locked():
            running = [m for m in self._all() if m["state"] == "running"]
            same = next((m for m in running if m["stream_id"] == stream_id), None)
            if same:
                return same["id"]
            if len(running) >= MAX_RUNNING:
                raise ValueError("other packages are being saved; try again in a minute")
            if shutil.disk_usage(self.root).free < self.min_free:
                raise ValueError("not enough free disk space for an evidence package")
            if self.prune(spare=1) >= self.max_packages:
                raise ValueError("all stored packages are pinned; unpin or delete one")
            if sum(m.get("size_bytes", 0) for m in self._all() if m["pinned"]) >= self.max_bytes:
                raise ValueError("the pinned packages fill the space for evidence; unpin or delete one")
            package = os.urandom(4).hex()
            meta = {"id": package, "stream_id": stream_id, "created": now, "state": "running", "pinned": False,
                    "automatic": automatic, "size_bytes": 0, "cause": channel.get("cause", ""),
                    "sentence": channel.get("sentence", ""), "error": ""}
            self._save(meta)
        if self.inline:
            self._build(meta, item)
        else:
            threading.Thread(target=self._build, args=(meta, item), name=f"evidence-{package}", daemon=True).start()
        return package

    # -------------------------------------------------------------- building
    def _touch(self, meta: dict[str, Any]) -> None:
        with self.locked():
            self._save(meta)

    def _build(self, meta: dict[str, Any], item: dict[str, Any]) -> None:
        work = self.root / f".work-{meta['id']}"
        try:
            work.mkdir(parents=True, exist_ok=True)
            self._collect(meta, item, work)
            meta.update(state="done", size_bytes=self.archive(meta["id"]).stat().st_size)
        except Exception as exc:  # the thread must always leave a final state
            meta.update(state="failed", error=scrub(str(exc), ((str(self.root), ""),))[:200] or type(exc).__name__)
        finally:
            shutil.rmtree(work, ignore_errors=True)
            self._touch(meta)
            self.prune(keep=meta["id"])

    def _collect(self, meta: dict[str, Any], item: dict[str, Any], work: Path) -> None:
        stream_id, created = meta["stream_id"], meta["created"]
        since = created - WINDOW_S
        contents: list[tuple[str, str]] = [("summary.txt", "this text"), ("report.html", "technical report")]
        missing: list[str] = []
        files: list[tuple[str, Path]] = []
        analysis = picture = None
        names: tuple[tuple[str, str], ...] = ()

        def attempt(what: str, call: Any) -> Any:
            try:
                return call()
            except Exception as exc:
                missing.append(f"{what}: {scrub(str(exc), ((str(self.root), ''),)) or type(exc).__name__}")
                return None

        # The stream first: the buffer moves on while the rest is read.
        last = item.get("last_packet_at")
        gap = max(0.0, created - last) if last else None
        keeps = item.get("capture_seconds")
        snapshot = None
        if gap is None or gap >= WINDOW_S:
            missing.append(f"Stream file: no data was received in the {WINDOW_S} seconds before saving.")
        else:
            taken: list[str] = []

            def take() -> Path | None:
                taken.append("tried")
                return self.source.snapshot(stream_id, since)

            snapshot = attempt("Stream file", take)
            if snapshot is None and taken and not any(m.startswith("Stream file") for m in missing):
                missing.append("Stream file: the rolling buffer of this input is not running.")
        try:
            if snapshot is not None:
                stream = work / "stream.ts"
                covered = keep_tail(snapshot, stream, max(1.0, WINDOW_S - gap)) if snapshot.stat().st_size else 0
                if covered == 0 and not (stream.exists() and stream.stat().st_size):
                    missing.append("Stream file: the rolling buffer is empty.")
                else:
                    files.append(("stream.ts", stream))
                    if covered is None:
                        length = "the rolling buffer as it was (the stream has no clock, so its length is unknown)"
                    else:
                        length = f"the last {covered:.0f} s received"
                    if gap >= 3:
                        length += f"; nothing arrived in the {gap:.0f} s before saving"
                    contents.append(("stream.ts", f"{length} ({_size(stream.stat().st_size)})"))
                    if keeps and keeps < WINDOW_S:
                        missing.append(f"Part of the {WINDOW_S} seconds: this input keeps only {keeps} s in its rolling buffer.")
                    elif covered is not None and covered < WINDOW_S - gap - 5:
                        missing.append(f"Part of the {WINDOW_S} seconds: the rolling buffer held only {covered:.0f} s.")
                    names = ((str(snapshot), "stream.ts"), (snapshot.name, "stream.ts"), (str(stream), "stream.ts"))
                    self._touch(meta)
                    analysis = attempt("Analysis of the stream", lambda: self.source.analyze(snapshot, stream))
        finally:
            if snapshot is not None:
                try:
                    self.source.discard(snapshot)
                except Exception:
                    pass
        self._touch(meta)

        found = attempt("Picture", lambda: self.source.thumbnail(stream_id))
        if found:
            picture, age = found
            path = work / "picture.jpg"
            path.write_bytes(picture)
            files.append(("picture.jpg", path))
            contents.append(("picture.jpg", "last picture" + (f", taken {age:.0f} s before saving" if age else "")))
        elif not any(m.startswith("Picture") for m in missing):
            missing.append("Picture: none is available for this input.")

        rows = attempt("Timeline", lambda: self.source.series(stream_id, since, created))
        events = attempt("Alarm history", lambda: self.source.events(stream_id, since, created))
        if rows is not None or events is not None:
            contents.append(("timeline.json", "one row per second, and the alarms"))
        if analysis:
            contents.append(("analysis.json", "full analysis of the stream"))

        doc = scrub({"name": item.get("name") or stream_id, "created": created, "automatic": meta["automatic"],
                     "channel": item.get("channel") or {}, "events": events, "contents": contents, "missing": missing}, names)
        analysis = scrub(analysis, names) if analysis else None
        if analysis:
            analysis.pop("path", None)
            analysis.pop("graphs", None)
        part = self.root / f".work-{meta['id']}" / "package.zip"
        with part.open("wb") as handle, zipfile.ZipFile(handle, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("summary.txt", summary_text(doc))
            archive.writestr("report.html", report_html(doc, analysis, picture))
            if rows is not None or events is not None:
                archive.writestr("timeline.json", json.dumps({"v": 1, "since": since, "until": created,
                                                              "seconds": rows, "events": doc["events"]}))
            if analysis:
                archive.writestr("analysis.json", json.dumps(analysis))
            for name, path in files:
                if name != "stream.ts":
                    archive.write(path, name)
                    continue
                info = zipfile.ZipInfo(name, time.gmtime(created)[:6])          # stored: compressing TS gains little
                info.file_size = path.stat().st_size
                with path.open("rb") as src, archive.open(info, "w") as dst:
                    _copy(src, dst, handle)
        part.replace(self.archive(meta["id"]))

    # -------------------------------------------------------------- automatic saving
    def auto_once(self, now: float | None = None) -> list[str]:
        """Save every channel that newly went Down, at most once per channel and hour."""
        now = time.time() if now is None else now
        if not self.settings()["automatic"]:
            return []
        saved = []
        for item in self.source.down_channels():
            stream_id, since = item.get("id"), (item.get("channel") or {}).get("since")
            with self.locked():
                last = self._read("automatic.json", {})
                seen = last.get(stream_id) or {}
                if seen and (seen.get("since") == since or now - seen.get("at", 0) < AUTO_EVERY_S):
                    continue
                last[stream_id] = {"at": now, "since": since}       # claimed before saving: the other replica skips it
                self._write("automatic.json", last)
            try:
                saved.append(self.create(stream_id, automatic=True, now=now))
            except (ValueError, OSError, UnknownInput):
                pass
        return saved

    def watch(self, stop: threading.Event | None = None, poll_s: float = AUTO_POLL_S) -> None:
        """Start the thread of automatic saving (once); it does nothing while the setting is off."""
        stop = stop or threading.Event()

        def run() -> None:
            while not stop.wait(poll_s):
                try:
                    self.auto_once()
                except Exception as exc:  # a source that is briefly away must not end the thread
                    print(f"evidence: automatic saving failed: {type(exc).__name__}")

        with self._lock:
            if self._watcher is None:
                self._watcher = threading.Thread(target=run, name="evidence-watch", daemon=True)
                self._watcher.start()


# ------------------------------------------------------------------ HTTP
def serve(handler: Any, evidence: Evidence, method: str, path: str, query: dict[str, str]) -> bool:
    """Answer an evidence request through `handler` (an ApiHandler); False, body unread, when `path` is not ours."""
    if path != PREFIX and not path.startswith(PREFIX + "/"):
        return False
    parts = [unquote(p) for p in path[len(PREFIX):].split("/")[1:]]

    def body() -> Any:
        if int(handler.headers.get("Content-Length", "0")) > 4096:
            handler.close_connection = True
            raise ValueError("request body too large")
        data = handler._request_json()
        if handler.headers.get_content_type() != "application/json":
            raise ValueError("send the request as application/json")
        if not isinstance(data, dict):
            raise ValueError("send a JSON object")
        return data

    def missing() -> None:
        handler.close_connection = method != "GET"
        handler._json({"error": "not found"}, 404)

    try:
        if not parts:
            if method == "GET":
                handler._json(evidence.list(query.get("stream_id")))
            elif method == "POST":
                stream_id = body().get("stream_id")
                if not isinstance(stream_id, str) or not stream_id:
                    raise ValueError("stream_id is required")
                handler._json({"id": evidence.create(stream_id)}, 202)
            else:
                missing()
        elif parts == ["settings"]:
            if method == "GET":
                handler._json(evidence.settings())
            elif method == "PUT":
                handler._json(evidence.set_settings(body()))
            else:
                missing()
        elif len(parts) == 1:
            if method == "GET":
                handler._json(evidence.get(parts[0]))
            elif method == "PUT":
                pinned = body().get("pinned")
                if type(pinned) is not bool:
                    raise ValueError("pinned must be true or false")
                handler._json(evidence.pin(parts[0], pinned))
            elif method == "DELETE":
                evidence.delete(parts[0])
                handler._json({"deleted": parts[0]})
            else:
                missing()
        elif len(parts) == 2 and parts[1] == "download" and method == "GET":
            if evidence.get(parts[0])["state"] != "done":
                handler._json({"error": "not ready"}, 404)
            else:
                handler._serve_file(evidence.archive(parts[0]), "application/zip", download=True)
        else:
            missing()
    except UnknownInput:
        handler._json({"error": "unknown input"}, 404)
    except UnknownPackage:
        handler._json({"error": "unknown package"}, 404)
    except (ValueError, OSError) as exc:
        handler._json({"error": str(exc)}, 400)
    return True


# ------------------------------------------------------------------ the single application
class ManagerSource(Source):
    def __init__(self, manager: Any, job: Any = None) -> None:
        self.manager, self.job = manager, job

    def item(self, stream_id: str) -> dict[str, Any] | None:
        return next((i for i in self.manager.status()["streams"] if i.get("id") == stream_id), None)

    def down_channels(self) -> list[dict[str, Any]]:
        return [i for i in self.manager.status(lite=True)["streams"] if (i.get("channel") or {}).get("state") == "down"]

    def snapshot(self, stream_id: str, since: float) -> Path | None:
        worker = self.manager.workers.get(stream_id)
        if worker is None:
            return None
        return Path(worker.capture(name=f".evidence-{stream_id}-{os.urandom(3).hex()}.ts", since=since))

    def thumbnail(self, stream_id: str) -> tuple[bytes, float | None] | None:
        deadline = time.time() + 10
        while True:
            profile, image = self.manager.thumbnail(stream_id)
            if not profile.get("pending") or time.time() >= deadline:
                break
            time.sleep(0.5)
        return (bytes(image), profile.get("age_s")) if image else None

    def analyze(self, snapshot: Path, trimmed: Path) -> dict[str, Any]:
        if self.job is None:
            from .worker import run_job
            self.job = run_job
        return self.job("analyze", {"path": str(trimmed)}, timeout=600)

    def series(self, stream_id: str, since: float, until: float) -> list[dict[str, Any]]:
        return self.manager.store.metric_series(stream_id, since, 1, until)

    def events(self, stream_id: str, since: float, until: float) -> list[dict[str, Any]]:
        from . import history
        filters = {"since": since, "until": until, "stream_id": stream_id, "stream_ids": [], "code": None,
                   "priority": None, "pid": None, "codes": [], "priorities": []}
        return history.episodes_report(self.manager.store, filters, until, 200)["rows"]


_CREATE = threading.Lock()


def of_manager(manager: Any) -> Evidence:
    """The packages of this application, next to its database."""
    with _CREATE:
        found = getattr(manager, "_evidence", None)
        if found is None:
            root = Path(manager.settings["database"]).parent / "evidence"
            found = manager._evidence = Evidence(root, ManagerSource(manager))
            if root.is_dir():
                found.recover()
                if found.settings()["automatic"]:
                    found.watch(getattr(manager, "_idle_stop", None))
        return found


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES). The first request of any kind that gets this far also
    resumes automatic saving after a restart."""
    manager = getattr(handler, "manager", None)
    if manager is None or not getattr(manager, "settings", {}).get("database"):
        return False
    evidence = of_manager(manager)
    if path != PREFIX and not path.startswith(PREFIX + "/"):
        return False
    serve(handler, evidence, method, path, query)
    if method == "PUT" and path == PREFIX + "/settings" and evidence.settings()["automatic"]:
        evidence.watch(getattr(manager, "_idle_stop", None))
    return True
