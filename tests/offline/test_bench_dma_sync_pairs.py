import contextlib
import io
from pathlib import Path
import runpy
import subprocess
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools/bench_dma_sync_visit.py"
main = runpy.run_path(str(SCRIPT))["main"]


class FirstProcessReached(Exception):
    pass


class PairCountTests(unittest.TestCase):
    def test_one_pair_is_rejected_before_starting_a_process(self):
        stderr = io.StringIO()
        with (patch.object(sys, "argv", [str(SCRIPT), "base", "--pairs", "1"]),
              patch.object(subprocess, "check_output", side_effect=FirstProcessReached) as process,
              contextlib.redirect_stderr(stderr),
              self.assertRaises(SystemExit) as failure):
            main()
        self.assertEqual(failure.exception.code, 2)
        self.assertIn("--pairs requires at least 2", stderr.getvalue())
        process.assert_not_called()

    def test_two_pairs_pass_argument_validation(self):
        with (patch.object(sys, "argv", [str(SCRIPT), "base", "--pairs", "2"]),
              patch.object(subprocess, "check_output", side_effect=FirstProcessReached) as process,
              self.assertRaises(FirstProcessReached)):
            main()
        self.assertEqual(process.call_args.args[0], ["git", "rev-parse", "base"])
