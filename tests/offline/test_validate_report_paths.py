"""Check validation diagnostics with synthetic paths containing spaces."""
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/validate_all.sh"


class ValidateReportPathTests(unittest.TestCase):
    def test_checkout_and_log_directory_with_spaces(self):
        source = SCRIPT.read_text()
        checkout, = (line for line in source.splitlines() if line.startswith("cd "))
        helpers = source[source.index("run_step() {"):source.index("# The scheduler.")]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "scratch checkout"
            logs = root / "step logs"
            logs.mkdir(parents=True)
            (root / "tools").mkdir()
            commands = """
LOGS='step logs'
probe() { printf '%s\\n' 'synthetic diagnostic with spaces'; return 9; }
run_step demo probe
printf 'step status: %s\\n' "$?"
run_warn_step scan CLEAN probe
"""
            result = subprocess.run(
                ["/bin/bash", "-c", checkout + "\n" + helpers + commands,
                 str(root / "tools/validate_all.sh")],
                cwd=tmp, capture_output=True, text=True, check=True, timeout=5,
            )
            self.assertEqual(result.stderr, "")
            self.assertEqual(result.stdout.splitlines(), [
                "FAIL demo (see step logs/demo.log)",
                "step status: 9",
                "WARN scan: synthetic diagnostic with spaces (see step logs/scan.log)",
            ])
            for name in ("demo", "scan"):
                self.assertEqual((logs / f"{name}.log").read_text(),
                                 "synthetic diagnostic with spaces\n")


if __name__ == "__main__":
    unittest.main()
