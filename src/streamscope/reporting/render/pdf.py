"""Optional PDF through WeasyPrint (HTML + paged-media CSS -> PDF). Never makes network or file requests.

WeasyPrint needs the system Pango library (>= 1.44). When the Python package or Pango is missing, `available()` is False,
`render_pdf()` returns a `PdfResult` with ok=False and `UNAVAILABLE` as the reason, and `to_pdf()` raises
`PdfUnavailable`; the UI then offers the browser's "Print / Save as PDF" on the HTML (same document, print CSS).
"""
from __future__ import annotations

import contextlib
import io
import logging
import threading
from dataclasses import dataclass, field
from typing import Any

UNAVAILABLE = "PDF output is not available on this server; use HTML and the browser's Save as PDF"
FALLBACK = "browser-print"

_lock = threading.Lock()
_probe: dict[str, Any] = {}  # the real import attempt, made once per process (a failed WeasyPrint import is not
#                              retried: re-running its cffi dlopen of a half-initialised GLib can crash the process;
#                              installing Pango therefore needs a service restart)
_state: dict[str, Any] = {}  # test override: {"module": ..., "detail": ...}


class PdfUnavailable(RuntimeError):
    pass


@dataclass
class PdfResult:
    ok: bool
    data: bytes | None = None
    reason: str = ""  # UNAVAILABLE, or the render error
    fallback: str = ""  # "browser-print" when ok is False
    blocked_urls: list[str] = field(default_factory=list)  # resources the document asked for and did not get

    @property
    def mime(self) -> str:
        return "application/pdf"


def _load() -> Any:
    """Import weasyprint once. Its import prints an install hint to stderr and raises OSError when Pango is missing;
    both are swallowed and logged once."""
    with _lock:
        if "module" in _state:
            return _state["module"]
        if "module" not in _probe:
            module, detail = None, ""
            sink = io.StringIO()
            try:
                with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                    import weasyprint  # type: ignore[import-not-found]
                module = weasyprint
            except ImportError as exc:
                detail = f"weasyprint is not installed ({exc})"
            except Exception as exc:  # noqa: BLE001  OSError: libpango missing, or a broken install
                detail = f"weasyprint cannot load its system libraries ({type(exc).__name__}: {exc})"
            if module is None:
                logging.getLogger(__name__).info("PDF output disabled: %s", detail)
            _probe["module"] = module
            _probe["detail"] = detail
        return _probe["module"]


def available() -> bool:
    return _load() is not None


def unavailable_detail() -> str:
    """Why PDF is off (for logs and an Admin/capabilities page), '' when available."""
    _load()
    return _state.get("detail", _probe.get("detail", ""))


def version() -> str:
    module = _load()
    return getattr(module, "__version__", "") if module is not None else ""


def _fetcher(module: Any, blocked: list[str]) -> Any:
    """A URL fetcher that serves only data: URIs and refuses everything else (http, https, file, ftp ...)."""
    urls = getattr(module, "urls", None)
    base = getattr(urls, "URLFetcher", None) if urls is not None else None
    if isinstance(base, type):  # WeasyPrint >= 68: fetcher objects

        class InlineOnly(base):  # type: ignore[misc, valid-type]
            def fetch(self, url: str, headers: Any = None) -> Any:
                if url.lower().startswith("data:"):
                    return super().fetch(url, headers)
                blocked.append(url)
                raise ValueError("external resources are disabled in reports")

        return InlineOnly(timeout=1, allowed_protocols=("data",))

    default = getattr(module, "default_url_fetcher")

    def inline_only(url: str, *args: Any, **kwargs: Any) -> Any:  # WeasyPrint < 68: plain function
        if url.lower().startswith("data:"):
            return default(url, *args, **kwargs)
        blocked.append(url)
        raise ValueError("external resources are disabled in reports")

    return inline_only


def render_pdf(html: str) -> PdfResult:
    """HTML from `html.document()` -> PdfResult. Never raises for a missing engine; render errors become ok=False."""
    module = _load()
    if module is None:
        return PdfResult(False, reason=UNAVAILABLE, fallback=FALLBACK)
    blocked: list[str] = []
    try:
        document = module.HTML(string=html, base_url=None, url_fetcher=_fetcher(module, blocked))
        data = document.write_pdf()
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning("PDF render failed: %s", exc)
        return PdfResult(False, reason=f"PDF render failed: {exc}", fallback=FALLBACK, blocked_urls=blocked)
    return PdfResult(True, data=data, blocked_urls=blocked)


def to_pdf(html: str) -> bytes:
    result = render_pdf(html)
    if not result.ok:
        raise PdfUnavailable(result.reason)
    assert result.data is not None
    return result.data


def _override_for_tests(module: Any, detail: str = "") -> None:
    """Replace the engine (a fake module, or None for 'unavailable') until `_reset_for_tests()`."""
    with _lock:
        _state["module"] = module
        _state["detail"] = detail


def _reset_for_tests() -> None:
    """Drop the override; the real probe result stays cached."""
    with _lock:
        _state.clear()
