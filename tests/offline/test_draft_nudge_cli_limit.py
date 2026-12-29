import contextlib
import io
from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, patch


MAIN = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools/draft_nudge.py"))["main"]


class DraftNudgeCliLimitTests(unittest.TestCase):
    def test_negative_limit_is_rejected_before_run(self):
        run = Mock()
        with patch.dict(MAIN.__globals__, run=run), contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as failure:
                MAIN(["--limit", "-1"])
        run.assert_not_called()
        self.assertEqual(failure.exception.code, 2)
        self.assertIn("--limit must be nonnegative", stderr.getvalue())

    def test_zero_and_positive_limits_reach_run(self):
        for limit in (0, 3):
            run = Mock(return_value=0)
            with self.subTest(limit=limit), patch.dict(MAIN.__globals__, run=run):
                self.assertEqual(MAIN(["--limit", str(limit)]), 0)
                self.assertEqual(run.call_args.args[2], limit)
