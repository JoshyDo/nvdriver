import contextlib
import io
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools/pcie_size_sweep.py"
main = runpy.run_path(str(SCRIPT))["main"]


class PcieSizeSweepCliTests(unittest.TestCase):
    def test_negative_device_fails_before_output_checks_or_runtime_import(self):
        argv = [str(SCRIPT), "--device", "-1", "--output", "unused.json"]
        with (patch.object(sys, "argv", argv),
              patch.dict(main.__globals__, output_journal=lambda _: self.fail("checked output")),
              contextlib.redirect_stderr(io.StringIO()) as stderr,
              self.assertRaises(SystemExit) as failure):
            main()
        self.assertEqual(failure.exception.code, 2)
        self.assertIn("--device must be a nonnegative CUDA ordinal", stderr.getvalue())
