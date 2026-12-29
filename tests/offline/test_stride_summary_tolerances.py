import contextlib
import io
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools/compare_stride_sweeps.py"
main = runpy.run_path(str(SCRIPT))["main"]


class StrideSummaryToleranceTests(unittest.TestCase):
    def test_invalid_summary_tolerances_fail_before_reading_input(self):
        for value in ("nan", "inf", "1,-1"):
            with (self.subTest(value=value),
                  patch.dict(main.__globals__, load=lambda _: self.fail("read input")),
                  contextlib.redirect_stderr(io.StringIO()) as stderr,
                  self.assertRaises(SystemExit) as failure):
                main(["a.csv", "b.csv", f"--within={value}"])
            self.assertEqual(failure.exception.code, 2)
            self.assertIn("--within requires finite, nonnegative percentages", stderr.getvalue())

    def test_zero_tolerance_remains_valid(self):
        key = (1024, 64)
        with (patch.dict(main.__globals__, load=lambda _: ({}, {key: 1.0}, {key: 0.0})),
              contextlib.redirect_stdout(io.StringIO()) as stdout):
            self.assertEqual(main(["a.csv", "b.csv", "--within", "0"]), 0)
        self.assertIn("within 0 %: 1 of 1", stdout.getvalue())
