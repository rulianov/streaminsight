"""AST identity of the vendored pure parts with the monolith's src/streamscope/notify.py (design 0, "Code reuse"). Byte-equal payloads depend on it.
The original comes from NT_BASELINE_NOTIFY (the image), else ./src of the repository (read-only reference)."""
from __future__ import annotations

import ast
import os
import unittest
from pathlib import Path

from notification_service import notify_vendored

HERE = Path(__file__).resolve()
CANDIDATES = [os.environ.get("NT_BASELINE_NOTIFY", ""), str(HERE.parents[3] / "src" / "streamscope" / "notify.py")]
ORIGINAL = next((Path(p) for p in CANDIDATES if p and Path(p).is_file()), None)
VENDORED = Path(notify_vendored.__file__)
EXCLUDED = {"_agent", "set_agent_version", "AGENT_VERSION"}                 # the one deliberate difference (User-Agent version is config)


def definitions(path: Path) -> dict[str, str]:
    out = {}
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            out[node.name] = ast.dump(node)
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            out[node.targets[0].id] = ast.dump(node)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            out[node.target.id] = ast.dump(node)
    return out


@unittest.skipUnless(ORIGINAL, "the baseline notify.py is not available")
class Vendored(unittest.TestCase):
    def test_every_vendored_definition_is_identical(self):
        original, vendored = definitions(ORIGINAL), definitions(VENDORED)
        checked = [name for name in vendored if name not in EXCLUDED]
        self.assertGreaterEqual(len(checked), 90)                       # 97 segments with email (cycle 17)
        for name in checked:
            with self.subTest(name):
                self.assertIn(name, original)
                self.assertEqual(original[name], vendored[name])

    def test_nothing_that_matters_is_missing(self):
        vendored = definitions(VENDORED)
        for name in ("render", "normalise", "normalise_channel", "public_channel", "instance", "http_request", "_when", "_duration", "_short", "_hint",
                     "ALARMS", "HEALTH", "STYLE", "ORDER", "DEFAULTS", "TELEGRAM_TOKEN", "STARTUP_GRACE_S", "SIGNAL_LOSS_S", "RESTORE_AFTER_S", "DeliveryError",
                     # cycle 17 (email), the names listed in docs/design/cycle17-stream-a.md
                     "SECRET_FIELDS", "EMAIL_TRANSPORTS", "SMTP_SECURITY", "SMTP_PORTS", "SMTP_DEFAULT_PORT", "EMAIL_ADDR", "MAIL_HOST", "GUID", "EMAIL_CTRL",
                     "MAX_RECIPIENTS", "EMAIL_ROWS", "MAX_CA_PEM", "SMTP_TIMEOUT_S", "GRAPH_LOGIN", "GRAPH_API", "GRAPH_SCOPE", "EMAIL_TINT", "EMAIL_WORD",
                     "DEFAULT_SUBJECT_PREFIX", "_GRAPH_TOKENS", "_GRAPH_LOCK",
                     "_header_text", "_forbidden_ip", "_addr", "_addresses", "_mail_host", "_plain", "_ca_pem", "normalise_email", "_is_server", "_email_counts",
                     "_email_count_text", "_email_inputs", "_email_worst", "_email_subject", "_email_duration", "_email_code", "_email_safe_link", "_email_head",
                     "_email_summary", "_email_zone", "_email_test_rows", "_email_ordered", "_email_text", "_email_html", "render_email", "_sample_items",
                     "build_message", "_scrub", "_tls_context", "_check_addr", "_smtp_error", "_smtp_login", "_smtp_send", "_http_post", "_retry_after",
                     "_graph_token", "_graph_send", "send_email"):
            self.assertIn(name, vendored)

    def test_types_include_email_and_the_vendored_code_has_no_free_names(self):
        """The generated module must be importable and self-contained: every global the vendored bodies read is defined or imported there."""
        import builtins
        tree = ast.parse(VENDORED.read_text())
        defined = set(dir(builtins))
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.ClassDef)):
                defined.add(n.name)
            elif isinstance(n, ast.Import):
                defined |= {a.asname or a.name.split(".")[0] for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                defined |= {a.asname or a.name for a in n.names}
            elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
                defined.add(n.id)
            elif isinstance(n, ast.arg):
                defined.add(n.arg)
            elif isinstance(n, ast.ExceptHandler) and n.name:
                defined.add(n.name)
        free = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in defined}
        self.assertEqual(free, set())
        self.assertEqual(list(notify_vendored.TYPES), ["teams", "slack", "telegram", "email"])

    def test_the_generator_reproduces_the_file(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("vendor_notify", HERE.parents[1] / "tools" / "vendor_notify.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            mod.TARGET = Path(d) / "out.py"
            self.assertEqual(mod.main.__module__, "vendor_notify")
            import sys
            argv, sys.argv = sys.argv, ["x", str(ORIGINAL)]
            try:
                mod.main()
            finally:
                sys.argv = argv
            self.assertEqual(mod.TARGET.read_text(), VENDORED.read_text())

    def test_user_agent_is_a_config_value(self):
        notify_vendored.set_agent_version("9.9.9")
        try:
            self.assertEqual(notify_vendored._agent(), "StreamInsight/9.9.9")
        finally:
            notify_vendored.set_agent_version("0.15.0")


if __name__ == "__main__":
    unittest.main()
