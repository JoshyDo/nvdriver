"""Check lowering without executing the generator's artifact-reading entry point."""

import ast
import unittest
from pathlib import Path

try:
    from pycparser import c_ast, c_parser
except ImportError:
    c_ast = c_parser = None


@unittest.skipIf(c_parser is None, "optional generator dependency pycparser is unavailable")
class ClockLevelProgramStepsTests(unittest.TestCase):
    def lower(self, source):
        path = Path(__file__).resolve().parents[2] / "tools/gpu_generate_clock_level_program.py"
        tree = ast.parse(path.read_text())
        # These lowering functions do not need ELF or decompiler inputs.
        names = {"op", "statement", "resolve_gotos"}
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
        namespace = {"c_ast": c_ast, "ops": [], "labels": {}, "fixups": []}
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"), namespace)
        function = c_parser.CParser().parse(source).ext[0]
        namespace["statement"](function.body)
        ops = namespace["ops"]
        namespace["resolve_gotos"](ops, namespace["labels"], namespace["fixups"])
        return ops

    def test_forward_and_backward_targets_keep_statement_order(self):
        self.assertEqual(
            self.lower("void f(void) { goto end; first: return; end: goto first; }"),
            [("Goto", 2), ("Return",), ("Goto", 1)],
        )

    def test_missing_target_reports_operation_and_label(self):
        with self.assertRaisesRegex(SystemExit, "operation 1 targets missing label absent"):
            self.lower("void f(void) { return; goto absent; }")
