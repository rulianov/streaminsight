"""PQ reports in pq-service (cycle 20 W6): API side (`ReportCatalog`) and the `report-worker` Job.

Same contract as the monolith (docs/design/cycle20-w6-report-api.md). Validation, rendering and file layout come from the
monolith modules `streamscope.pq_report` / `streamscope.pq_reports` (shared helpers and `produce()`); only storage
differs: templates and the report queue are PostgreSQL tables, files live in `PQ_RESULTS_DIR/reports/<id>/`.
Live metadata comes from media-catalog (`PQ_CATALOG_URL`), thumbnails from media-inspector (`PQ_INSPECTOR_URL`).
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from streamscope import pq_report, pq_reports
from streamscope.reporting import render as r

from .config import Config
from .log import log

META_TIMEOUT_S = 2.0


def meta_lookup(base_url: str) -> Callable[[str], dict[str, Any] | None] | None:
    """media-catalog `GET /v1/files/meta?path=` (2 s); None on any failure (the job snapshot is the fallback)."""
    if not base_url:
        return None
    cache: dict[str, dict[str, Any] | None] = {}

    def lookup(path: str) -> dict[str, Any] | None:
        if path not in cache:
            try:
                with urllib.request.urlopen(f"{base_url}/v1/files/meta?" + urllib.parse.urlencode({"path": path}),
                                            timeout=META_TIMEOUT_S) as response:
                    data = json.loads(response.read())
                cache[path] = data if isinstance(data, dict) else None
            except Exception as exc:
                log("report.meta_unavailable", level="warning", path=path, error=str(exc)[:200])
                cache[path] = None
        return cache[path]
    return lookup


def size_lookup(path: str) -> int | None:
    try:
        return os.stat(path).st_size
    except OSError:
        return None


class ReportCatalog:
    """API side of reports. `catalog` is the jobs Catalog (job docs + result files)."""

    def __init__(self, catalog: Any, store: Any, cfg: Config) -> None:
        self.catalog, self.store, self.cfg = catalog, store, cfg
        self.root = Path(cfg.results_dir) / "reports"
        self.meta = meta_lookup(cfg.catalog_url)

    @staticmethod
    def pdf_ok() -> bool:
        return r.pdf_available()

    def capabilities(self) -> dict[str, Any]:
        return pq_report.capabilities(self.pdf_ok(), r.PDF_UNAVAILABLE)

    # ---------------------------------------------------------------- templates
    def templates(self) -> dict[str, Any]:
        return {"templates": pq_reports.builtin_templates(self.pdf_ok()) + self.store.templates()}

    def template(self, template_id: str) -> dict[str, Any]:
        if template_id in pq_report.BUILTIN_TEMPLATES:
            return next(t for t in pq_reports.builtin_templates(self.pdf_ok()) if t["id"] == template_id)
        item = self.store.get_template(template_id) if pq_report.TEMPLATE_ID_RE.fullmatch(template_id) else None
        if item is None:
            raise ValueError("template not found")
        return item

    def save_template(self, data: Any, template_id: str | None = None) -> dict[str, Any]:
        doc = pq_report.clean_template(data, require_name=True)
        if any(t["name"].lower() == doc["name"].lower() for t in pq_report.BUILTIN_TEMPLATES.values()):
            raise ValueError(f'a template named "{doc["name"]}" already exists')
        now = time.time()
        if template_id is None:
            item = {"id": f"tpl-{uuid.uuid4().hex[:8]}", "builtin": False, "created": now, "updated": now, **doc}
        else:
            if template_id in pq_report.BUILTIN_TEMPLATES:
                raise ValueError("built-in templates are read-only")
            old = self.store.get_template(template_id) if pq_report.TEMPLATE_ID_RE.fullmatch(template_id) else None
            if old is None:
                raise ValueError("template not found")
            item = {**old, **doc, "updated": now}
        refusal = self.store.save_template(item, pq_reports.MAX_TEMPLATES, template_id is None)
        if refusal == "exists":
            raise ValueError(f'a template named "{doc["name"]}" already exists')
        if refusal == "full":
            raise ValueError(f"at most {pq_reports.MAX_TEMPLATES} templates can be saved")
        if refusal == "missing":
            raise ValueError("template not found")
        return item

    def delete_template(self, template_id: str) -> dict[str, Any]:
        if template_id in pq_report.BUILTIN_TEMPLATES:
            raise ValueError("built-in templates are read-only")
        if not self.store.delete_template(template_id):
            raise ValueError("template not found")
        return {"deleted": template_id}

    # ---------------------------------------------------------------- reports
    def _resolve(self, data: Any, results: bool) -> tuple[dict, dict, str | None, list]:
        request = pq_report.clean_request(data)
        if request["template_id"]:
            item = self.template(request["template_id"])
            template, template_id = pq_report.clean_template(pq_reports.template_body(item)), item["id"]
        else:
            template, template_id = request["template"], None
        pq_reports.check_pdf(request["formats"] or template["formats"], self.pdf_ok())
        if not results:
            docs = [self.store.get_doc(job_id) for job_id in request["job_ids"]]
            pq_reports.check_jobs(docs, request["job_ids"])
            return request, template, template_id, [(d, {}) for d in docs]
        docs = []
        for job_id in request["job_ids"]:
            try:
                docs.append(self.catalog.get(job_id))
            except ValueError:
                docs.append(None)
        pq_reports.check_jobs(docs, request["job_ids"])
        return request, template, template_id, [({k: v for k, v in d.items() if k != "result"}, d.get("result") or {})
                                                for d in docs]

    def create(self, data: Any) -> dict[str, Any]:
        request, template, template_id, entries = self._resolve(data, results=False)
        formats = request["formats"] or template["formats"]
        title = pq_report.resolve_title(template["title"], request["title"],
                                        pq_report.set_names(doc for doc, _ in entries))
        doc = pq_reports.new_report_doc(request, template, template_id, formats, title)
        if not self.store.insert_report(doc, pq_reports.MAX_ACTIVE):
            raise ValueError(pq_reports.QUEUE_FULL)
        log("report.queued", id=doc["id"], jobs=doc["jobs"], formats=formats)
        return pq_reports.public(doc)

    def preview(self, data: Any) -> bytes:
        request = pq_report.clean_request(data)
        if len(request["job_ids"]) > pq_report.PREVIEW_MAX_JOBS:
            raise ValueError(f"preview takes at most {pq_report.PREVIEW_MAX_JOBS} comparisons")
        request, template, _, entries = self._resolve(data, results=True)
        return pq_reports.preview_html(request, template, entries, self.meta, size_lookup, self.cfg.report_tz)

    def list(self) -> dict[str, Any]:
        return pq_reports.listing(self.store.list_reports(), self.cfg.max_reports, self.cfg.reports_max_bytes,
                                  self.store.last_pruned())

    def _doc(self, report_id: str) -> dict[str, Any]:
        doc = self.store.get_report(report_id) if pq_reports.REPORT_ID_RE.fullmatch(report_id) else None
        if doc is None:
            raise ValueError("report not found")
        return doc

    def get(self, report_id: str) -> dict[str, Any]:
        return pq_reports.public(self._doc(report_id))

    def pin(self, report_id: str, data: Any) -> dict[str, Any]:
        pinned = pq_reports.clean_pin(data)
        self._doc(report_id)
        doc = self.store.set_report_pinned(report_id, pinned)
        if doc is None:
            raise ValueError("report not found")
        return pq_reports.public(doc)

    def delete(self, report_id: str) -> dict[str, Any]:
        """Remove the row (a running worker notices at its next heartbeat and stops) and the files."""
        self._doc(report_id)
        if self.store.delete_report(report_id) is None:
            raise ValueError("report not found")
        shutil.rmtree(self.root / report_id, ignore_errors=True)
        log("report.deleted", id=report_id)
        return {"deleted": report_id}

    def file(self, report_id: str, fmt: Any) -> tuple[Path, dict[str, Any]]:
        item = pq_reports.download_name(self._doc(report_id), fmt)
        path = self.root / report_id / item["name"]
        if not path.is_file():
            raise FileNotFoundError(f"this report has no {fmt} file")
        return path, item


# ---------------------------------------------------------------- report-worker Job

class Cancelled(Exception):
    pass


def prune(store: Any, cfg: Config) -> list[str]:
    victims = pq_reports.prune_plan(store.list_reports(), cfg.max_reports, cfg.reports_max_bytes)
    for report_id in victims:
        if store.delete_report(report_id) is not None:
            shutil.rmtree(Path(cfg.results_dir) / "reports" / report_id, ignore_errors=True)
            log("report.pruned", id=report_id)
    if victims:
        store.mark_pruned(time.time())
    return victims


def run_report_worker(cfg: Config, store: Any, install_signals: bool = True,
                      thumbnails: Callable[[dict, dict, int], tuple[bytes, bytes]] | None = None) -> int:
    """Claim one queued report, render it at low priority, save, prune, exit 0 (also when the report failed)."""
    doc = store.claim_report(cfg.pod_name)
    if doc is None:
        log("report-worker.idle", msg="nothing queued")
        return 0
    try:
        os.nice(pq_reports.NICE_LEVEL)
    except OSError:
        pass
    log("report.claimed", id=doc["id"], pod=cfg.pod_name, jobs=doc.get("jobs"))
    state = {"progress": 0.0, "phase": "", "cancelled": False, "stopping": False}
    halt = threading.Event()

    def beat() -> None:
        while not halt.wait(cfg.heartbeat_s):
            try:
                if not store.heartbeat_report(doc["id"], cfg.pod_name, state["progress"], state["phase"]):
                    state["cancelled"] = True
                    log("report.cancel", id=doc["id"], reason="row deleted or no longer owned")
            except Exception as exc:  # DB hiccup: keep going; the reaper only acts after PQ_STALE_S
                log("heartbeat.error", level="warning", id=doc["id"], error=str(exc)[:200])

    def on_term(_signum: int, _frame: Any) -> None:
        state["stopping"] = True

    if install_signals:
        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGINT, on_term)

    def progress(value: float, phase: str) -> None:
        if state["cancelled"] or state["stopping"]:
            raise Cancelled()
        state["progress"], state["phase"] = round(value, 3), phase

    if thumbnails is None and cfg.inspector_url:
        def thumbnails(job_doc: dict, result: dict, picture: int) -> tuple[bytes, bytes]:
            from streamscope import pq_frames
            return pq_frames.thumbnail_pair(job_doc, result, picture, pq_report.THUMB_WIDTH, base_url=cfg.inspector_url)

    threading.Thread(target=beat, name="report-heartbeat", daemon=True).start()
    out_dir = Path(cfg.results_dir) / "reports" / doc["id"]
    started = time.time()
    try:
        entries = []
        for job_id in doc["job_ids"]:
            job = store.get_doc(job_id)
            path = Path(cfg.results_dir) / f"{job_id}.result.json"
            if job is None or job.get("status") != "complete" or not path.is_file():
                raise ValueError(f"comparison {job_id} is no longer available")
            entries.append((job, json.loads(path.read_text())))
        produced = pq_reports.produce(doc, entries, out_dir, meta_lookup=meta_lookup(cfg.catalog_url),
                                      size_lookup=size_lookup, thumbnails=thumbnails, progress=progress,
                                      tz=cfg.report_tz)
        if thumbnails is None and any(s["type"] == "worst_segments" and s.get("thumbnails")
                                      for s in doc["template"]["sections"]):
            produced["warnings"].append("thumbnails need PQ_INSPECTOR_URL (media-inspector); none were added")
        doc.update(status="complete", progress=1.0, phase="", finished=time.time(), **produced)
    except Cancelled:
        halt.set()
        shutil.rmtree(out_dir, ignore_errors=True)
        log("report.stopped", id=doc["id"], cancelled=state["cancelled"], sigterm=state["stopping"])
        return 0  # deleted: nothing to save; SIGTERM: the reaper re-queues after PQ_STALE_S
    except Exception as exc:
        doc.update(status="failed", phase="", finished=time.time(), error=str(exc)[:500])
    finally:
        halt.set()
    stored = store.save_report_from_worker(doc, cfg.pod_name)
    if not stored:
        shutil.rmtree(out_dir, ignore_errors=True)
    elif doc["status"] == "failed":
        shutil.rmtree(out_dir, ignore_errors=True)
    log("report.finished", id=doc["id"], status=doc["status"], stored=stored, seconds=round(time.time() - started, 1),
        error=doc.get("error"), size=doc.get("size"))
    try:
        prune(store, cfg)
    except Exception as exc:
        log("report.prune_error", level="warning", error=str(exc)[:200])
    return 0
