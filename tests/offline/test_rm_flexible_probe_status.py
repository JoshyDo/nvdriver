from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch


class FlexibleProbeTests(unittest.TestCase):
    def test_requires_success_and_all_member_lines(self):
        script = Path(__file__).resolve().parents[2] / "tools/diff_rm_layouts.py"
        compare = runpy.run_path(str(script))["compiled_layouts"]
        plain = {"Example": "type = struct {\nint count;\nchar data[];\n}"}
        full = "@@Example\n/* 0 | 4 */ int count;\n/* 4 | - */ char data[];\n/* total size (bytes): 4 */\n"
        partial = full.replace("/* 0 | 4 */ int count;\n", "")
        repeated = full.replace("/* 0 | 4 */ int count;", "/* 4 | - */ char data[];")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(compare.__globals__, build=lambda *_: None):
            root = Path(tmp)
            for output, error in (
                (full, subprocess.CalledProcessError(7, ["fake-probe"], output=full)),
                (partial, None),
                (repeated, None),
                (full, None),
            ):
                with self.subTest(output=output, error=error), patch.object(
                    subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output), side_effect=error
                ) as run:
                    args = (root, root, root, "580", "", plain)
                    if error:
                        with self.assertRaises(subprocess.CalledProcessError):
                            compare(*args)
                        self.assertTrue(run.call_args.kwargs["check"])
                    elif output == partial:
                        with self.assertRaisesRegex(SystemExit, "580: incomplete compiler layout for Example"):
                            compare(*args)
                    elif output == repeated:
                        with self.assertRaisesRegex(SystemExit, "expected int count;"):
                            compare(*args)
                    else:
                        self.assertIn("int count;", compare(*args)["Example"])
