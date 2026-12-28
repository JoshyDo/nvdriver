"""Expose the standalone GA10x command queue fixture to offline discovery."""
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]


class Ga10xCmdqPushTests(unittest.TestCase):
    def test_simulated_command_queue(self):
        subprocess.run(
            [sys.executable, str(ROOT / "tools/test_ga10x_cmdq_push.py"),
             str(ROOT / "src/nvidia/kernel/ga10x_gsp.rs"),
             str(ROOT / "src/nvidia/src/gpu/ga10x_gsp.rs")],
            check=True, timeout=90,
        )


if __name__ == "__main__":
    unittest.main()
