from pathlib import Path
import runpy
import subprocess
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "bench_hardware_index.py"


class HardwareIndexBaselineRefTests(unittest.TestCase):
    def test_baseline_requires_one_commit_before_reading_sources(self):
        main = runpy.run_path(str(SCRIPT))["main"]
        command = ["git", "rev-parse", "--verify", "--end-of-options", "baseline^{commit}"]
        failure = subprocess.CalledProcessError(128, command)
        with (
            patch.object(sys, "argv", [str(SCRIPT), "baseline"]),
            patch("subprocess.check_output", side_effect=failure) as git,
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                main()
        git.assert_called_once_with(
            command, cwd=SCRIPT.parents[1], text=True, timeout=main.__globals__["GIT_TIMEOUT"],
        )


if __name__ == "__main__":
    unittest.main()
