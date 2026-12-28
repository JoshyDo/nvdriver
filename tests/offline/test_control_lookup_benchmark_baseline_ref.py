import contextlib
import io
from pathlib import Path
import runpy
import subprocess
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "bench_control_lookup.py"


class ControlLookupBaselineRefTests(unittest.TestCase):
    def test_tree_is_rejected_before_fetching_baseline_sources(self):
        bench = runpy.run_path(str(SCRIPT))["main"]
        expected = ["git", "rev-parse", "--verify", "--end-of-options", "synthetic-tree^{commit}"]

        def fake_git(command, **kwargs):
            self.assertEqual(command, expected)
            raise subprocess.CalledProcessError(128, command)

        stderr = io.StringIO()
        with patch.object(sys, "argv", [str(SCRIPT), "synthetic-tree", "--no-affinity"]), \
                patch("subprocess.check_output", side_effect=fake_git) as git, \
                contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as error:
                bench()
        self.assertEqual(error.exception.code, 2)
        self.assertIn("baseline must resolve to a commit", stderr.getvalue())
        git.assert_called_once()


if __name__ == "__main__":
    unittest.main()
