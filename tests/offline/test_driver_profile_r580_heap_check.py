import ast
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


class R580HeapCheckTests(unittest.TestCase):
    def test_missing_output_reports_path_without_traceback(self):
        source = (Path(__file__).resolve().parents[2] / "tools/driver_profile.py").read_text()
        tree = ast.parse(source)
        functions = [ast.get_source_segment(source, node)
                     for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in ("die", "cmd_r580_heap")]
        self.assertEqual(len(functions), 2)
        harness = """
import json
from pathlib import Path
from types import SimpleNamespace

ROOT = Path.cwd()
R580_FW_HEAP_JSON = ROOT / "analysis/r580_fw_heap.json"
gmc_facts = SimpleNamespace(checkout_release=lambda *args: ROOT,
                           fw_heap=lambda tree: {"SIZE": 4})
"""
        with TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, "-B", "-c", harness + "\n\n".join(functions)
                 + "\nraise SystemExit(cmd_r580_heap(SimpleNamespace(ogkm='stub', check=True)))"],
                cwd=directory, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr,
                             "driver_profile: analysis/r580_fw_heap.json is missing: run without --check\n")
            self.assertFalse((Path(directory) / "analysis/r580_fw_heap.json").exists())


if __name__ == "__main__":
    unittest.main()
