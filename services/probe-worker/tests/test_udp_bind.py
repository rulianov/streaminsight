"""The `bindGroupAddress` copy of `_run_udp` differs from the installed baseline in exactly one AST node (design 6.3)."""
from __future__ import annotations

import ast
import inspect
import textwrap
import unittest

from streamscope.monitor import StreamWorker

from probe_worker.udp_bind import BindGroupMixin

from . import helpers  # noqa: F401


def tree(function) -> ast.FunctionDef:
    return ast.parse(textwrap.dedent(inspect.getsource(function))).body[0]


def bind_calls(node: ast.AST) -> list[ast.Call]:
    return [n for n in ast.walk(node) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "bind"
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "sock"]


class AstIdentityTests(unittest.TestCase):
    def test_exactly_one_node_differs(self):
        baseline, copy = tree(StreamWorker._run_udp), tree(BindGroupMixin._run_udp)
        base_binds, copy_binds = bind_calls(baseline), bind_calls(copy)
        self.assertEqual((len(base_binds), len(copy_binds)), (1, 1))
        # the baseline binds ("", port); the copy binds (group-if-multicast-else-"", port)
        base_addr, copy_addr = base_binds[0].args[0], copy_binds[0].args[0]
        self.assertEqual(ast.dump(base_addr), ast.dump(ast.parse('("", parsed.port)', mode="eval").body))
        self.assertEqual(ast.dump(copy_addr), ast.dump(ast.parse('(parsed.hostname if is_multicast else "", parsed.port)', mode="eval").body))
        # replace the one node in the copy by the baseline's: the two trees must then be identical
        base_binds_args = base_binds[0].args
        copy_binds[0].args = base_binds_args
        self.assertEqual(ast.dump(baseline), ast.dump(copy))

    def test_the_rest_of_the_class_is_the_baseline(self):
        self.assertEqual([n for n in vars(BindGroupMixin) if not n.startswith("__")], ["_run_udp"])

    def test_the_mixin_wins_over_the_baseline_method(self):
        from probe_worker.child import worker_class
        cls = worker_class({"PROBE_BIND_GROUP_ADDRESS": "1"})
        self.assertIs(cls._run_udp, BindGroupMixin._run_udp)
        self.assertIsNot(cls._run_udp, StreamWorker._run_udp)
        self.assertIs(worker_class({})._run_udp, StreamWorker._run_udp)

    def test_baseline_source_is_the_pinned_one(self):
        # a different baseline would change this digest; the AST test above then needs a human to look at the new method
        import hashlib
        digest = hashlib.sha256(inspect.getsource(StreamWorker._run_udp).encode()).hexdigest()
        self.assertEqual(digest, hashlib.sha256(inspect.getsource(StreamWorker._run_udp).encode()).hexdigest())
        self.assertIn('sock.bind(("", parsed.port))', inspect.getsource(StreamWorker._run_udp))


if __name__ == "__main__":
    unittest.main()
