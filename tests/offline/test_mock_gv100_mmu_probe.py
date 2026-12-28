import ast
from pathlib import Path
import unittest


class MmuProbeTests(unittest.TestCase):
    def test_partial_or_repeated_probe_rows_do_not_pass(self):
        source = Path(__file__).resolve().parents[2] / "tools/mock_gv100_diff.py"
        tree = ast.parse(source.read_text())
        names = {"_compare_mmu_probe", "check_uvm_mmu_v1_bit_parity"}
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
        namespace = {"_compile_and_run_c": lambda *args, **kwargs: output}
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), "exec"), namespace)
        complete = (
            "sked ca000000001\npoison 800000011bad0007\nsys_rwa_uc 501234561\n"
            "vid_ro_c 80000000007fdf05\npeer3_rw_c 260800011\npde_dual 100001e007ffe01\n"
        )
        check = namespace["check_uvm_mmu_v1_bit_parity"]
        output = complete
        self.assertTrue(check()["passed"])
        for output, error in (
            ("", "missing probe result"),
            (complete.split("\n", 1)[1], "missing probe result"),
            (complete + complete.splitlines()[0] + "\n", "duplicate probe result"),
        ):
            with self.subTest(error=error, output=output):
                result = check()
                self.assertFalse(result["passed"])
                self.assertIn(error, [item.get("error") for item in result["diffs"]])
