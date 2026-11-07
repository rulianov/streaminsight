"""The copied code is the baseline's code: the AST of every copied method equals the baseline's (no PostgreSQL needed)."""
from __future__ import annotations

import ast
import inspect
import textwrap
import unittest

from streamscope.monitor import MonitorManager

from metrics_service.manager import HistoryManager


def tree(fn) -> str:
    return ast.dump(ast.parse(textwrap.dedent(inspect.getsource(fn))))


class Verbatim(unittest.TestCase):
    def test_methods_equal_the_baseline(self):
        for name in ("bitrate_history", "_worker", "srt_report"):
            self.assertEqual(tree(getattr(HistoryManager, name)), tree(getattr(MonitorManager, name)), name)

    def test_api_branches_use_the_baseline_helpers(self):
        from streamscope import app
        from metrics_service import api
        self.assertIs(api.history_window, app.history_window)

    def test_the_four_branches_equal_the_baseline_text(self):
        """The statements of the copied do_GET branches, compared as AST to the baseline's do_GET."""
        from streamscope.app import ApiHandler
        src = ast.parse(textwrap.dedent(inspect.getsource(ApiHandler.do_GET)))
        wanted = {}

        def key(node: ast.If) -> str:
            return ast.unparse(node.test)

        def walk(n: ast.If) -> None:
            wanted[key(n)] = [ast.dump(x) for x in n.body]
            for o in n.orelse:
                if isinstance(o, ast.If):
                    walk(o)

        top = [n for n in ast.walk(src) if isinstance(n, ast.If) and "/api/status" in ast.unparse(n.test)][0]
        walk(top)
        from metrics_service import api as ours
        mine = ast.parse(textwrap.dedent(inspect.getsource(ours.make_handler)))
        found = {}
        for n in ast.walk(mine):
            if isinstance(n, ast.If):
                found[key(n)] = [ast.dump(x) for x in n.body]
        for test in ('path.startswith(\'/api/streams/\') and path.endswith(\'/srt\')', 'path.startswith(\'/api/streams/\') and path.endswith(\'/series\')',
                     'path.startswith(\'/api/streams/\') and path.endswith(\'/bitrates\')'):
            self.assertIn(test, wanted)
            self.assertEqual(found[test], wanted[test], test)


if __name__ == "__main__":
    unittest.main()
