import contextlib
import io
from pathlib import Path
import runpy
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools/gp106/memory_placement.py"


class PlacementPathsTests(unittest.TestCase):
    def test_conflicting_output_paths_are_rejected_before_starting_oracle(self):
        oracle = types.ModuleType("check_gpu_memory_placement_binary")
        oracle.build_template = Mock()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for output, report in (
                ("hidden.txt", "report.json"),
                ("dram-extra.txt", "report.json"),
                ("placement.txt", "./placement.txt"),
                ("placement.txt", "./hidden.txt"),
                ("placement.txt", "./dram-extra.txt"),
            ):
                with self.subTest(output=output, report=report):
                    stderr = io.StringIO()
                    with (
                        patch.dict(sys.modules, {oracle.__name__: oracle}),
                        patch.object(sys, "path", sys.path.copy()),
                        patch.object(sys, "argv", [str(SCRIPT), "--output", str(root / output),
                                                   "--report", str(root / report)]),
                        contextlib.redirect_stderr(stderr),
                        self.assertRaises(SystemExit) as failure,
                    ):
                        runpy.run_path(str(SCRIPT), run_name="__main__")
                    self.assertEqual(failure.exception.code, 2)
                    self.assertIn("placement, hidden, DRAM and report paths must be distinct",
                                  stderr.getvalue())
                    oracle.build_template.assert_not_called()
                    self.assertEqual(list(root.iterdir()), [])
