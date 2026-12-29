import ast
import json
from pathlib import Path
import unittest


class LiveTimerResultLineTests(unittest.TestCase):
    def test_only_a_complete_result_line_counts(self):
        source = Path(__file__).resolve().parents[2] / "tools/check_original_live_timer_init.py"
        function = next(node for node in ast.parse(source.read_text()).body
                        if isinstance(node, ast.FunctionDef) and node.name == "has_cuda_result")
        namespace = {"json": json}
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), "exec"), namespace)
        check = namespace["has_cuda_result"]
        result = '{"passed":true,"verified_words":64,"context_destroyed":true}'
        self.assertTrue(check(f"diagnostic\r\n{result}\r\n"))
        for output in (f"diagnostic: {result}\n",
                       '{"passed":true}\n{"verified_words":64,"context_destroyed":true}\n',
                       result.replace('"verified_words":64', '"verified_words":640')):
            with self.subTest(output=output):
                self.assertFalse(check(output))
