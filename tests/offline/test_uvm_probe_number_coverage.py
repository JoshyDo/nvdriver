from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch


class UvmProbeCoverageTests(unittest.TestCase):
    def test_partial_numeric_output_does_not_hide_a_declared_ioctl(self):
        source = Path(__file__).resolve().parents[2] / "tools/diff_uvm_ioctls.py"
        collect = runpy.run_path(str(source))["collect"]
        macros = "#define UVM_FIRST UVM_IOCTL_BASE(7)\n#define UVM_SECOND UVM_IOCTL_BASE(8)\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            uvm = root / "kernel-open/nvidia-uvm"
            uvm.mkdir(parents=True)
            for name in ("uvm.c", *collect.__globals__["HEADERS"]):
                (uvm / name).write_text(macros if name == "uvm_ioctl.h" else "")
            for output in ("UVM_FIRST 7\n", ""):
                with self.subTest(output=output), patch.dict(collect.__globals__):
                    replies = [subprocess.CompletedProcess([], 0, text, "")
                               for text in (macros, "", "", output, "")]
                    with patch("subprocess.run") as actual, patch.dict(
                        collect.__globals__, _run_bounded=lambda *_, **__: replies.pop(0)
                    ):
                        with self.assertRaisesRegex(SystemExit, "580: missing ioctl probe results: .*UVM_SECOND"):
                            collect(root, root, "580")
                        actual.assert_not_called()
                        self.assertEqual(len(replies), 1)
