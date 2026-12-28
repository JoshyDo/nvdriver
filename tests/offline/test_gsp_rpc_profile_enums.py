from contextlib import redirect_stderr
import io
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch


class RpcEnumTests(unittest.TestCase):
    def test_namespaces_are_independent_and_comments_are_not_records(self):
        script = Path(__file__).resolve().parents[2] / "tools/gsp_rpc_profile.py"
        with patch("subprocess.Popen", side_effect=AssertionError("external process forbidden")):
            enums = runpy.run_path(str(script))["enums"]
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                header = root / "src/nvidia/inc/kernel/vgpu/rpc_global_enums.h"
                header.parent.mkdir(parents=True)
                header.write_text(
                    "#if FEATURE\nX(GSP, SHARED, 5)\n#endif\n"
                    "E(SHARED, 9)\nX(GSP, NUM_FUNCTIONS, 6)\nE(NUM_EVENTS, 10)\n"
                    "/* Earlier spelling: X(GSP, SHARED, 4) */\n"
                )
                self.assertEqual(enums(root), (
                    {"SHARED": 5, "NUM_FUNCTIONS": 6},
                    {"SHARED": 9, "NUM_EVENTS": 10},
                ))

    def test_conflicting_names_fail_without_rejecting_numeric_aliases(self):
        script = Path(__file__).resolve().parents[2] / "tools/gsp_rpc_profile.py"
        with patch("subprocess.Popen", side_effect=AssertionError("external process forbidden")):
            enums = runpy.run_path(str(script))["enums"]
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                header = root / "src/nvidia/inc/kernel/vgpu/rpc_global_enums.h"
                header.parent.mkdir(parents=True)
                baseline = (
                    "X(GSP, REQUEST, 5)\nX(GSP, REQUEST, 0x5)\nX(GSP, ALIAS, 5)\n"
                    "X(GSP, NUM_FUNCTIONS, 6)\nE(EVENT, 1)\nE(NUM_EVENTS, 2)\n"
                )
                header.write_text(baseline)
                self.assertEqual(enums(root), (
                    {"REQUEST": 5, "ALIAS": 5, "NUM_FUNCTIONS": 6},
                    {"EVENT": 1, "NUM_EVENTS": 2},
                ))
                for row, name in (("X(GSP, REQUEST, 4)", "REQUEST"), ("E(EVENT, 0)", "EVENT")):
                    with self.subTest(name=name):
                        header.write_text(baseline + row + "\n")
                        with redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as error:
                            enums(root)
                        self.assertEqual(error.exception.code, 1)
                        self.assertIn(f"conflicting values for {name}", stderr.getvalue())
