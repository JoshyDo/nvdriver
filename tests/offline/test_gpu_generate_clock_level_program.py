import ast
from pathlib import Path
import re
import unittest

try:
    from pycparser import c_ast, c_parser
except ImportError:
    c_ast = c_parser = None


SCRIPT = Path(__file__).resolve().parents[2] / "tools/gpu_generate_clock_level_program.py"


@unittest.skipIf(c_parser is None, "pycparser is unavailable")
class ClockProgramLoweringTests(unittest.TestCase):
    def setUp(self):
        # Load only lowering helpers; the script entry point consumes real artifacts.
        tree = ast.parse(SCRIPT.read_text(), filename=str(SCRIPT))
        helpers = ast.Module(
            body=[node for node in tree.body if isinstance(node, ast.FunctionDef)],
            type_ignores=[],
        )
        self.state = {
            "c_ast": c_ast, "re": re, "vars": {}, "exprs": [], "intern": {},
            "ops": [], "calls": {},
        }
        exec(compile(helpers, str(SCRIPT), "exec"), self.state)

    @staticmethod
    def body(source):
        return c_parser.CParser().parse(f"void example(void) {{ {source} }}").ext[0].body

    def test_uninitialized_declaration_needs_no_operation(self):
        self.state["statement"](self.body("int value; return;"))
        self.assertEqual(self.state["ops"], [("Return",)])

    def test_initialized_declaration_is_not_silently_discarded(self):
        for initializer in ("42", "side_effect()"):
            with self.subTest(initializer=initializer):
                with self.assertRaisesRegex(TypeError, "initializer"):
                    self.state["statement"](self.body(f"int value = {initializer};"))

    def test_unsupported_statement_and_expression_already_fail(self):
        for source in ("while (1) {}", "consume(1 ? 2 : 3);"):
            with self.subTest(source=source), self.assertRaises(TypeError):
                self.state["statement"](self.body(source))
