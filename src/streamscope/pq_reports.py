"""PQ report queue, templates and storage for the monolith (cycle 20 W6; contract docs/cycle20-w6-report-api.md).

Reports are generated one at a time in a niced child process (`python -m streamscope.pq_reports run <dir>`), so
rendering (and WeasyPrint, when installed) can neither starve the live receivers nor crash the service. Files live in
`<pq_dir>/reports/<id>/` next to `report.json`; templates in `<pq_dir>/reports/templates.json`.

`produce()` is the storage-independent part (load inputs, build the model, render, write files); pq-service's report
worker calls it as well.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable

from . import pq_report
from .reporting import render as r

REPORT_ID_RE = re.compile(r"[0-9]{10}-[0-9a-f]{8}")
MAX_REPORTS = 200
MAX_BYTES = 5 << 30
MAX_ACTIVE = 10
MAX_TEMPLATES = 50
NICE_LEVEL = 10
REPORT_TIMEOUT_S = 3600
QUEUE_FULL = "too many reports are waiting; wait for some to finish"
WARN_DAYS = 7


# ---------------------------------------------------------------- shared helpers (monolith and pq-service)

def new_report_id() -> str:
    return f"{int(time.time())}-{uuid.uuid4().hex[:8]}"


def builtin_templates(pdf_ok: bool) -> list[dict[str, Any]]:
    """Built-in template items (contract 2.3). Without PDF support their `formats` drop `pdf` (falling back to html)."""
    out = []
    for template_id, template in pq_report.BUILTIN_TEMPLATES.items():
        doc = pq_report.clean_template(template)
        if not pdf_ok:
            doc["formats"] = [f for f in doc["formats"] if f != "pdf"] or ["html"]
        out.append({"id": template_id, "builtin": True, "created": 0, "updated": 0, **doc})
    return out


def template_body(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if k not in ("id", "builtin", "created", "updated")}


def check_pdf(formats: list[str], pdf_ok: bool) -> None:
    if "pdf" in formats and not pdf_ok:
        raise ValueError(r.PDF_UNAVAILABLE)


def new_report_doc(request: dict[str, Any], template: dict[str, Any], template_id: str | None,
                   formats: list[str], title: str) -> dict[str, Any]:
    return {"id": new_report_id(), "status": "queued", "progress": 0.0, "phase": "", "created": time.time(),
            "title": title, "notes": request["notes"], "job_ids": list(request["job_ids"]),
            "jobs": len(request["job_ids"]), "template_id": template_id, "template": template, "formats": formats,
            "files": [], "unavailable": {}, "size": 0, "pinned": False, "warnings": [],
            "title_override": request["title"]}


def check_jobs(docs: list[dict[str, Any] | None], ids: list[str]) -> None:
    for job_id, doc in zip(ids, docs):
        if doc is None:
            raise ValueError("comparison not found")
        if doc.get("status") != "complete":
            raise ValueError(f"comparison {job_id} is not complete")


def produce(report: dict[str, Any], entries: list[tuple[dict[str, Any], dict[str, Any]]], out_dir: Path, *,
            meta_lookup: Callable[[str], dict[str, Any] | None] | None = None,
            size_lookup: Callable[[str], int | None] | None = None,
            thumbnails: Callable[[dict, dict, int], tuple[bytes, bytes]] | None = None,
            progress: Callable[[float, str], None] | None = None, tz: Any = "UTC") -> dict[str, Any]:
    """Render `report` from (job doc, result) pairs into `out_dir`. Returns {title, files, unavailable, warnings, size}."""
    model = pq_report.build_model(entries, meta_lookup, size_lookup)
    template = report["template"]
    title = pq_report.resolve_title(template["title"], report.get("title_override") or "", model["set_names"])
    outputs, unavailable, warnings = pq_report.generate(
        model, template, report["formats"], title=title, notes=report.get("notes") or "", created=report["created"],
        tz=tz, thumbnails=thumbnails, progress=progress)
    out_dir.mkdir(parents=True, exist_ok=True)
    files = []
    for out in outputs:
        target = out_dir / out.filename
        temporary = out_dir / f".{out.filename}.tmp"
        temporary.write_bytes(out.data)
        temporary.replace(target)
        files.append({"format": out.format, "name": out.filename, "size": out.size, "mime": out.mime})
    return {"title": title, "files": files, "unavailable": unavailable, "warnings": warnings,
            "size": sum(f["size"] for f in files)}


def preview_html(request: dict[str, Any], template: dict[str, Any],
                 entries: list[tuple[dict[str, Any], dict[str, Any]]],
                 meta_lookup: Callable[[str], dict[str, Any] | None] | None = None,
                 size_lookup: Callable[[str], int | None] | None = None, tz: Any = "UTC") -> bytes:
    """POST /api/pq/reports/preview: HTML only, no thumbnails (contract 3.2)."""
    if len(request["job_ids"]) > pq_report.PREVIEW_MAX_JOBS:
        raise ValueError(f"preview takes at most {pq_report.PREVIEW_MAX_JOBS} comparisons")
    model = pq_report.build_model(entries, meta_lookup, size_lookup)
    title = pq_report.resolve_title(template["title"], request["title"], model["set_names"])
    return pq_report.render_html(model, template, title=title, notes=request["notes"], created=time.time(),
                                 tz=tz).encode("utf-8")


def public(doc: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in doc.items() if k not in ("title_override", "cancel")}


def prune_plan(docs: list[dict[str, Any]], max_reports: int, max_bytes: int) -> list[str]:
    """Ids to delete, oldest unpinned finished first, until count and size are within the limits."""
    count, total = len(docs), sum(int(d.get("size") or 0) for d in docs)
    victims = []
    for doc in sorted(docs, key=lambda d: d["created"]):
        if count <= max_reports and total <= max_bytes:
            break
        if doc.get("pinned") or doc.get("status") not in ("complete", "failed"):
            continue
        victims.append(doc["id"])
        count -= 1
        total -= int(doc.get("size") or 0)
    return victims


def listing(docs: list[dict[str, Any]], max_reports: int, max_bytes: int, last_pruned: float = 0) -> dict[str, Any]:
    total = sum(int(d.get("size") or 0) for d in docs)
    warning = ""
    if last_pruned and last_pruned > time.time() - WARN_DAYS * 86400:
        warning = "Old reports were deleted automatically to stay within the storage limit; pin reports to keep them."
    elif len(docs) >= .9 * max_reports or total >= .9 * max_bytes:
        warning = "Reports are close to the storage limit; the oldest unpinned reports will be deleted first."
    return {"reports": [public(d) for d in sorted(docs, key=lambda d: d["created"], reverse=True)],
            "total_bytes": total, "max_bytes": max_bytes, "max_reports": max_reports, "warning": warning}


def clean_pin(data: Any) -> bool:
    if not isinstance(data, dict) or set(data) != {"pinned"} or type(data["pinned"]) is not bool:
        raise ValueError("send {\"pinned\": true|false}")
    return data["pinned"]


def download_name(doc: dict[str, Any], fmt: Any) -> dict[str, Any]:
    if fmt not in pq_report.FORMATS:
        raise ValueError("format must be html, pdf, csv or xlsx")
    item = next((f for f in doc.get("files") or [] if f["format"] == fmt), None)
    if doc.get("status") != "complete" or item is None:
        raise FileNotFoundError(f"this report has no {fmt} file")
    return item


# ---------------------------------------------------------------- monolith store + queue

class PqReports:
    def __init__(self, pq_dir: Path, pq: Any, meta_lookup: Callable[[str], dict[str, Any] | None] | None = None,
                 cache_dir: Path | None = None, max_bytes: int = MAX_BYTES, max_reports: int = MAX_REPORTS,
                 tz: str = "UTC", start: bool = True) -> None:
        self.root = Path(pq_dir) / "reports"
        self.root.mkdir(parents=True, exist_ok=True)
        self.pq = pq
        self.meta_lookup = meta_lookup
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.max_bytes, self.max_reports, self.tz = int(max_bytes), int(max_reports), tz
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.process: subprocess.Popen | None = None
        self.current: str | None = None
        self.reports: dict[str, dict[str, Any]] = {}
        self.last_pruned = 0.0
        for path in self.root.glob("*/report.json"):
            try:
                doc = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if doc.get("status") == "running":
                doc.update(status="queued", progress=0.0, phase="")
                self._save(doc)
            self.reports[doc["id"]] = doc
        try:
            self.last_pruned = float(json.loads((self.root / "state.json").read_text()).get("last_pruned", 0))
        except (OSError, ValueError, AttributeError):
            pass
        if start:
            threading.Thread(target=self._loop, name="pq-reports", daemon=True).start()

    # ---------------------------------------------------------------- capabilities, templates
    @staticmethod
    def pdf_ok() -> bool:
        return r.pdf_available()

    def capabilities(self) -> dict[str, Any]:
        return pq_report.capabilities(self.pdf_ok(), r.PDF_UNAVAILABLE)

    def _templates_file(self) -> Path:
        return self.root / "templates.json"

    def _load_templates(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self._templates_file().read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_templates(self, items: dict[str, dict[str, Any]]) -> None:
        temporary = self.root / "templates.json.tmp"
        temporary.write_text(json.dumps(items))
        temporary.replace(self._templates_file())

    def templates(self) -> dict[str, Any]:
        saved = sorted(self._load_templates().values(), key=lambda t: (t["name"].lower(), t["id"]))
        return {"templates": builtin_templates(self.pdf_ok()) + saved}

    def template(self, template_id: str) -> dict[str, Any]:
        for item in self.templates()["templates"]:
            if item["id"] == template_id:
                return item
        raise ValueError("template not found")

    def _check_name(self, items: dict[str, dict[str, Any]], name: str, own: str | None = None) -> None:
        if any(t["name"].lower() == name.lower() and t["id"] != own for t in items.values()) or \
                any(t["name"].lower() == name.lower() for t in pq_report.BUILTIN_TEMPLATES.values()):
            raise ValueError(f'a template named "{name}" already exists')

    def save_template(self, data: Any, template_id: str | None = None) -> dict[str, Any]:
        doc = pq_report.clean_template(data, require_name=True)
        with self.lock:
            items = self._load_templates()
            now = time.time()
            if template_id is None:
                if len(items) >= MAX_TEMPLATES:
                    raise ValueError(f"at most {MAX_TEMPLATES} templates can be saved")
                self._check_name(items, doc["name"])
                item = {"id": f"tpl-{uuid.uuid4().hex[:8]}", "builtin": False, "created": now, "updated": now, **doc}
            else:
                if template_id in pq_report.BUILTIN_TEMPLATES:
                    raise ValueError("built-in templates are read-only")
                if template_id not in items:
                    raise ValueError("template not found")
                self._check_name(items, doc["name"], template_id)
                item = {**items[template_id], **doc, "updated": now}
            items[item["id"]] = item
            self._write_templates(items)
        return item

    def delete_template(self, template_id: str) -> dict[str, Any]:
        if template_id in pq_report.BUILTIN_TEMPLATES:
            raise ValueError("built-in templates are read-only")
        with self.lock:
            items = self._load_templates()
            if items.pop(template_id, None) is None:
                raise ValueError("template not found")
            self._write_templates(items)
        return {"deleted": template_id}

    # ---------------------------------------------------------------- reports
    def _dir(self, report_id: str) -> Path:
        return self.root / report_id

    def _save(self, doc: dict[str, Any]) -> None:
        folder = self._dir(doc["id"])
        folder.mkdir(parents=True, exist_ok=True)
        temporary = folder / "report.json.tmp"
        temporary.write_text(json.dumps({k: v for k, v in doc.items() if k != "cancel"}))
        temporary.replace(folder / "report.json")

    def _report(self, report_id: str) -> dict[str, Any]:
        if not isinstance(report_id, str) or not REPORT_ID_RE.fullmatch(report_id) or report_id not in self.reports:
            raise ValueError("report not found")
        return self.reports[report_id]

    def _resolve(self, data: Any, results: bool = True) -> tuple[dict, dict, str | None, list]:
        """Validated request, template, template id and (job doc, result) pairs (result {} when results=False)."""
        request = pq_report.clean_request(data)
        if request["template_id"]:
            item = self.template(request["template_id"])
            template, template_id = pq_report.clean_template(template_body(item)), item["id"]
        else:
            template, template_id = request["template"], None
        formats = request["formats"] or template["formats"]
        check_pdf(formats, self.pdf_ok())
        docs = []
        for job_id in request["job_ids"]:
            try:
                docs.append(self.pq.get(job_id) if results else dict(self.pq._job(job_id)))
            except ValueError:
                docs.append(None)
        check_jobs(docs, request["job_ids"])
        return request, template, template_id, [(d, d.get("result") or {}) for d in docs]

    @staticmethod
    def size_lookup(path: str) -> int | None:
        try:
            return os.stat(path).st_size
        except OSError:
            return None

    def create(self, data: Any) -> dict[str, Any]:
        request, template, template_id, entries = self._resolve(data, results=False)
        formats = request["formats"] or template["formats"]
        title = pq_report.resolve_title(template["title"], request["title"],
                                        pq_report.set_names(doc for doc, _ in entries))
        doc = new_report_doc(request, template, template_id, formats, title)
        with self.lock:
            if sum(d["status"] in ("queued", "running") for d in self.reports.values()) >= MAX_ACTIVE:
                raise ValueError(QUEUE_FULL)
            self.reports[doc["id"]] = doc
            self._save(doc)
        self.wake.set()
        return public(doc)

    def preview(self, data: Any) -> bytes:
        request = pq_report.clean_request(data)
        if len(request["job_ids"]) > pq_report.PREVIEW_MAX_JOBS:  # before loading any result
            raise ValueError(f"preview takes at most {pq_report.PREVIEW_MAX_JOBS} comparisons")
        request, template, _, entries = self._resolve(data)
        return preview_html(request, template, entries, self.meta_lookup, self.size_lookup, self.tz)

    def list(self) -> dict[str, Any]:
        with self.lock:
            docs = [dict(d) for d in self.reports.values()]
        return listing(docs, self.max_reports, self.max_bytes, self.last_pruned)

    def get(self, report_id: str) -> dict[str, Any]:
        return public(dict(self._report(report_id)))

    def pin(self, report_id: str, data: Any) -> dict[str, Any]:
        pinned = clean_pin(data)
        with self.lock:
            doc = self._report(report_id)
            doc["pinned"] = pinned
            self._save(doc)
            return public(dict(doc))

    def delete(self, report_id: str) -> dict[str, Any]:
        with self.lock:
            doc = self._report(report_id)
            if doc["status"] == "running" and self.current == report_id:
                doc["cancel"] = True
                self._kill()
            self.reports.pop(report_id)
        shutil.rmtree(self._dir(report_id), ignore_errors=True)
        return {"deleted": report_id}

    def file(self, report_id: str, fmt: Any) -> tuple[Path, dict[str, Any]]:
        doc = self._report(report_id)
        item = download_name(doc, fmt)
        path = self._dir(report_id) / item["name"]
        if not path.is_file():
            raise FileNotFoundError(f"this report has no {fmt} file")
        return path, item

    # ---------------------------------------------------------------- worker
    def _kill(self) -> None:
        if self.process and self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:  # macOS answers this while the group is exiting
                self.process.kill()

    def stop(self) -> None:
        self.stopping.set()
        self.wake.set()
        with self.lock:
            self._kill()

    def _loop(self) -> None:
        while not self.stopping.is_set():
            with self.lock:
                queued = sorted((d for d in self.reports.values() if d["status"] == "queued"),
                                key=lambda d: d["created"])
                doc = queued[0] if queued else None
                if doc:
                    doc.update(status="running", started=time.time(), progress=0.0, phase="")
                    self.current = doc["id"]
                    self._save(doc)
            if not doc:
                self.wake.wait(5)
                self.wake.clear()
                continue
            self._run(doc)
            with self.lock:
                self.current = None
            self.prune()

    def _inputs(self, doc: dict[str, Any]) -> dict[str, Any]:
        """Everything the child needs: job docs + result paths, live metadata and sizes (read here, where the store is)."""
        jobs, meta, sizes = [], {}, {}
        for job_id in doc["job_ids"]:
            job = self.pq.get(job_id)
            if job.get("status") != "complete" or "result" not in job:
                raise ValueError(f"comparison {job_id} is no longer available")
            result = job.pop("result")
            jobs.append({"doc": job, "result_path": str(Path(self.pq.root) / f"{job_id}.result.json")})
            for side in ("reference", "output"):
                path = (result.get(side) or {}).get("path") or job[side]["path"]
                if path not in meta and self.meta_lookup:
                    try:
                        meta[path] = self.meta_lookup(path)
                    except Exception:
                        meta[path] = None
                sizes[path] = self.size_lookup(path)
        return {"report": doc, "jobs": jobs, "meta": meta, "sizes": sizes, "tz": self.tz,
                "cache_dir": str(self.cache_dir) if self.cache_dir else None}

    def _run(self, doc: dict[str, Any]) -> None:
        folder = self._dir(doc["id"])
        tail: deque[str] = deque(maxlen=12)
        try:
            (folder / "input.json").write_text(json.dumps(self._inputs(doc), default=str))
            with self.lock:
                if doc.get("cancel") or self.stopping.is_set():
                    return
                self.process = subprocess.Popen([sys.executable, "-m", "streamscope.pq_reports", "run", str(folder)],
                                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                                start_new_session=True)
            timer = threading.Timer(REPORT_TIMEOUT_S, self._kill)
            timer.start()
            assert self.process.stderr is not None
            for line in self.process.stderr:
                if line.startswith("PROGRESS "):
                    parts = line.rstrip("\n").split(" ", 2)
                    try:
                        doc["progress"] = round(float(parts[1]), 3)
                    except (IndexError, ValueError):
                        pass
                    doc["phase"] = parts[2] if len(parts) > 2 else ""
                elif line.strip():
                    tail.append(line.rstrip())
            code = self.process.wait()
            self.process.stderr.close()
            timer.cancel()
            if code:
                message = next((line[7:] for line in reversed(tail) if line.startswith("ERROR: ")), None)
                raise ValueError(message or ("cancelled" if doc.get("cancel") else
                                             tail[-1] if tail else f"the report stopped (exit {code})"))
            produced = json.loads((folder / "output.json").read_text())
            doc.update(status="complete", progress=1.0, phase="", finished=time.time(), **produced)
        except Exception as exc:
            if self.stopping.is_set() and not doc.get("cancel"):
                doc.update(status="queued", progress=0.0, phase="")
            else:
                doc.update(status="failed", phase="", finished=time.time(), error=str(exc)[:500])
        finally:
            self.process = None
            for name in ("input.json", "output.json"):
                (folder / name).unlink(missing_ok=True)
            with self.lock:
                if doc["id"] in self.reports:
                    self._save(doc)
                else:
                    shutil.rmtree(folder, ignore_errors=True)

    def prune(self) -> list[str]:
        with self.lock:
            victims = prune_plan(list(self.reports.values()), self.max_reports, self.max_bytes)
            for report_id in victims:
                self.reports.pop(report_id, None)
            if victims:
                self.last_pruned = time.time()
                (self.root / "state.json").write_text(json.dumps({"last_pruned": self.last_pruned}))
        for report_id in victims:
            shutil.rmtree(self._dir(report_id), ignore_errors=True)
        return victims


# ---------------------------------------------------------------- child process

def _child(folder: Path) -> int:
    try:
        os.nice(NICE_LEVEL)
    except OSError:
        pass
    data = json.loads((folder / "input.json").read_text())
    entries = [(item["doc"], json.loads(Path(item["result_path"]).read_text())) for item in data["jobs"]]
    meta, sizes = data.get("meta") or {}, data.get("sizes") or {}
    cache_dir = Path(data["cache_dir"]) if data.get("cache_dir") else None

    def thumbnails(job_doc: dict, result: dict, picture: int) -> tuple[bytes, bytes]:
        from . import pq_frames
        return pq_frames.thumbnail_pair(job_doc, result, picture, pq_report.THUMB_WIDTH, cache_dir=cache_dir)

    def progress(value: float, phase: str) -> None:
        print(f"PROGRESS {value:.3f} {phase}", file=sys.stderr, flush=True)

    from . import cachectl
    # cycle 24: the frame folders and indexes the report reads are leased while it renders
    with cachectl.job_scope({"holder": f"report:{str(data['report'].get('id', ''))[:13]}"} if cache_dir else None):
        produced = produce(data["report"], entries, folder, meta_lookup=meta.get, size_lookup=sizes.get,
                           thumbnails=thumbnails, progress=progress, tz=data.get("tz") or "UTC")
    temporary = folder / "output.json.tmp"
    temporary.write_text(json.dumps(produced))
    temporary.replace(folder / "output.json")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or args[0] != "run":
        print("usage: python -m streamscope.pq_reports run <report dir>", file=sys.stderr)
        return 2
    try:
        return _child(Path(args[1]))
    except Exception as exc:
        print(f"ERROR: {str(exc)[:400]}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
