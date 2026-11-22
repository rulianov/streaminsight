"""Shared renderer (cycle 22 W0): optional PDF (WeasyPrint).

Without WeasyPrint/Pango the fallback is tested (clear 'unavailable' result, browser-print hint). The inline-only URL
fetcher is tested against fake WeasyPrint modules for both fetcher APIs (function < 68, URLFetcher class >= 68). The real
smoke test runs only when WeasyPrint imports.
"""
from __future__ import annotations

import io
import types
import unittest

from streamscope.reporting import render as r
from streamscope.reporting.render import pdf

from .test_render_html import sample_document


def _with_module(module):
    pdf._override_for_tests(module, "" if module is not None else "test: forced off")


class Fallback(unittest.TestCase):
    def tearDown(self):
        pdf._reset_for_tests()

    def test_unavailable_result(self):
        _with_module(None)
        self.assertFalse(r.pdf_available())
        res = r.render_pdf("<p>x</p>")
        self.assertEqual((res.ok, res.data, res.reason, res.fallback), (False, None, r.PDF_UNAVAILABLE, "browser-print"))
        with self.assertRaises(r.PdfUnavailable) as ctx:
            r.to_pdf("<p>x</p>")
        self.assertIn("Save as PDF", str(ctx.exception))
        self.assertEqual(pdf.unavailable_detail(), "test: forced off")
        built = r.build_outputs(["pdf", "html"], html="<p>x</p>", tables=[], kind="r", name="n", period="")
        self.assertEqual([o.format for o in built.outputs], ["html"])
        self.assertEqual(built.unavailable, {"pdf": r.PDF_UNAVAILABLE})

    def test_real_probe_never_raises(self):
        pdf._reset_for_tests()
        self.assertIs(pdf.available(), pdf.available())  # probed once, cached
        self.assertIsInstance(pdf.available(), bool)
        self.assertIsInstance(pdf.unavailable_detail(), str)
        if not pdf.available():
            self.assertTrue(pdf.unavailable_detail())


class _FakeOpener:
    """Stands in for urllib's OpenerDirector base of weasyprint.urls.URLFetcher."""

    def __init__(self, timeout=10, allowed_protocols=None, **kwargs):
        self.timeout = timeout
        self.allowed = allowed_protocols
        self.served = []

    def fetch(self, url, headers=None):
        self.served.append(url)
        return {"string": b"ok", "mime_type": "image/png"}

    def __call__(self, url):
        return self.fetch(url)


def _fake_module(new_api: bool, urls_to_request):
    calls = {"served": []}

    class HTML:
        def __init__(self, string, base_url, url_fetcher):
            assert base_url is None
            self.string = string
            self.fetcher = url_fetcher

        def write_pdf(self):
            for url in urls_to_request:
                try:
                    self.fetcher(url)
                    calls["served"].append(url)
                except ValueError:
                    pass  # WeasyPrint logs a warning and renders without the resource
            return b"%PDF-1.7 fake"

    mod = types.SimpleNamespace(HTML=HTML, __version__="fake")
    if new_api:
        mod.urls = types.SimpleNamespace(URLFetcher=_FakeOpener)
    else:
        mod.default_url_fetcher = lambda url, *a, **k: {"string": b"ok"}
    return mod, calls


class InlineOnlyFetcher(unittest.TestCase):
    URLS = ["data:image/png;base64,iVBORw0KGgo=", "https://evil.example/x.png", "file:///etc/passwd", "http://10.0.0.1/"]

    def tearDown(self):
        pdf._reset_for_tests()

    def check(self, new_api):
        mod, calls = _fake_module(new_api, self.URLS)
        _with_module(mod)
        res = r.render_pdf("<p>x</p>")
        self.assertTrue(res.ok)
        self.assertEqual(res.data, b"%PDF-1.7 fake")
        self.assertEqual(calls["served"], self.URLS[:1])
        self.assertEqual(res.blocked_urls, self.URLS[1:])
        self.assertEqual(pdf.version(), "fake")

    def test_fetcher_class_api(self):
        self.check(True)

    def test_fetcher_function_api(self):
        self.check(False)

    def test_render_error_is_a_result(self):
        mod, _ = _fake_module(True, [])

        def boom(self):
            raise RuntimeError("layout failed")

        mod.HTML.write_pdf = boom
        _with_module(mod)
        res = r.render_pdf("<p>x</p>")
        self.assertFalse(res.ok)
        self.assertIn("layout failed", res.reason)
        self.assertEqual(res.fallback, "browser-print")


@unittest.skipUnless(pdf.available(), "WeasyPrint (with Pango) not importable: PDF smoke test skipped")
class RealPdf(unittest.TestCase):
    def test_smoke(self):
        html = sample_document().replace("</main>", '<img src="https://example.invalid/x.png" alt=""></main>')
        res = r.render_pdf(html)
        self.assertTrue(res.ok, res.reason)
        self.assertTrue(res.data.startswith(b"%PDF"))
        self.assertIn("https://example.invalid/x.png", res.blocked_urls)
        try:
            from pypdf import PdfReader
        except ImportError:
            return
        reader = PdfReader(io.BytesIO(res.data))
        self.assertGreaterEqual(len(reader.pages), 1)
        text = "".join(p.extract_text() for p in reader.pages)
        self.assertIn("Availability", text)
        self.assertIn("99.950 %", text)


if __name__ == "__main__":
    unittest.main()
