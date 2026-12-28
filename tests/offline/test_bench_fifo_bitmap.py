import contextlib
import io
from pathlib import Path
import runpy
import subprocess
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools/bench_fifo_bitmap.py"
main = runpy.run_path(str(SCRIPT))["main"]


class FirstProcessReached(Exception):
    pass


class FifoBitmapCliTests(unittest.TestCase):
    def test_nonpositive_pairs_fail_before_starting_a_process(self):
        for count in ("0", "-1"):
            with (self.subTest(count=count),
                  patch.object(sys, "argv", [str(SCRIPT), "base", "--pairs", count]),
                  patch.object(subprocess, "check_output", side_effect=FirstProcessReached) as process,
                  contextlib.redirect_stderr(io.StringIO()) as stderr,
                  self.assertRaises(SystemExit) as failure):
                main()
            self.assertEqual(failure.exception.code, 2)
            self.assertIn("--pairs must be at least 1", stderr.getvalue())
            process.assert_not_called()

    def test_one_pair_passes_argument_validation(self):
        with (patch.object(sys, "argv", [str(SCRIPT), "base", "--pairs", "1"]),
              patch.object(subprocess, "check_output", side_effect=FirstProcessReached) as process,
              self.assertRaises(FirstProcessReached)):
            main()
        self.assertEqual(process.call_args.args[0], ["git", "rev-parse", "base"])
