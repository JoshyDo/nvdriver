import contextlib
from hashlib import sha256
import io
import json
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "bench_hardware_index.py"


class HardwareIndexBenchmarkProvenanceTests(unittest.TestCase):
    def test_candidate_head_describes_sources_before_measurement(self):
        bench = runpy.run_path(str(SCRIPT))["main"]
        head = "source-revision"
        fixture = b"synthetic candidate"

        def fake_output(command, **kwargs):
            if command[:2] == ["git", "rev-parse"]:
                return head if command[2] == "HEAD" else "baseline-revision"
            if command[:2] == ["git", "show"]:
                return b"synthetic baseline"
            if command[0] == "rustc":
                return "synthetic rustc"
            return "1\n" * 11

        def fake_build(*args, **kwargs):
            nonlocal head
            head = "later-revision"

        stdout = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(sys, "argv", [str(SCRIPT), "baseline"]))
            stack.enter_context(patch("subprocess.check_output", side_effect=fake_output))
            stack.enter_context(patch("platform.platform", return_value="synthetic host"))
            stack.enter_context(patch("pathlib.Path.read_bytes", return_value=fixture))
            stack.enter_context(patch("os.sched_getaffinity", return_value={0}, create=True))
            stack.enter_context(patch("os.sched_setaffinity", create=True))
            stack.enter_context(patch.dict(bench.__globals__, {"run_in_process_group": fake_build}))
            stack.enter_context(contextlib.redirect_stdout(stdout))
            bench()

        report = json.loads(stdout.getvalue())
        self.assertEqual(report["candidate_head"], "source-revision")
        self.assertEqual(report["candidate_sha256"], [sha256(fixture).hexdigest()] * 2)


if __name__ == "__main__":
    unittest.main()
