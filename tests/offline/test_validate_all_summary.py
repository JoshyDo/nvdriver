"""Run the public validation entry point with inert command doubles only."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[2] / "tools/validate_all.sh"
PASS = "test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"


class ValidateSummaryTests(unittest.TestCase):
    def run_validation(self, log, status):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            shutil.copyfile(SCRIPT, root / "tools/validate_all.sh")
            bins = root / "bin"
            bins.mkdir()
            stub = bins / "stub"
            stub.write_text('#!/bin/sh\ncase "${0##*/}" in\n'
                            'cargo) if [ "$1" = test ]; then\n'
                            'printf "%s" "$STUB_LOG"\nexit "$STUB_STATUS"\nfi ;;\n'
                            'esac\nexit 0\n')
            stub.chmod(0o755)
            for command in ("cargo", "python3", "sh", "bash", "env", "make", "sudo",
                            "sha256sum", "modinfo"):
                (bins / command).symlink_to(stub)
            env = dict(os.environ, HOME=str(root / "home"), PATH=f"{bins}:/usr/bin:/bin",
                       STUB_LOG=log, STUB_STATUS=str(status), NV_RS_SKIP_LIVE="1", REA_PYTHON="python3",
                       NV_RS_STOCK_KMODS_DIR=str(root / "missing-stock"))
            for key in ("BASH_ENV", "ENV"):
                env.pop(key, None)
            return subprocess.run(["/bin/bash", str(root / "tools/validate_all.sh"),
                                   "--offline"], env=env, capture_output=True,
                                  text=True, timeout=20)

    def test_success(self):
        result = self.run_validation(PASS + PASS, 0)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("cargo test exit status: 0", result.stdout)
        self.assertIn("observed tests passed 4 failed 0", result.stdout)

    def test_abort_after_completed_suite(self):
        result = self.run_validation(PASS + "fatal runtime error: stack overflow\n", 101)
        self.assertEqual(result.returncode, 1)
        self.assertIn("FAIL test", result.stdout)
        self.assertIn("cargo test exit status: 101", result.stdout)
        self.assertIn("partial; cargo test failed", result.stdout)
        self.assertIn("observed tests passed 2 failed 0", result.stdout)

    def test_failure_without_results(self):
        result = self.run_validation("error: compilation failed\n", 101)
        self.assertEqual(result.returncode, 1)
        self.assertIn("test counts unavailable", result.stdout)
        self.assertNotIn("tests passed 0 failed 0", result.stdout)

    def test_success_without_results(self):
        result = self.run_validation("", 0)
        self.assertEqual(result.returncode, 0)
        self.assertIn("test counts unavailable", result.stdout)

    def test_non_summary_line_does_not_inflate_counts(self):
        result = self.run_validation("diagnostic: test result: ok. 99 passed; 8 failed;\n" + PASS, 0)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("observed tests passed 2 failed 0", result.stdout)

    def test_assertion_failure(self):
        result = self.run_validation(PASS.replace("ok. 2 passed; 0 failed", "FAILED. 1 passed; 1 failed"), 101)
        self.assertEqual(result.returncode, 1)
        self.assertIn("observed tests passed 1 failed 1", result.stdout)


if __name__ == "__main__":
    unittest.main()
