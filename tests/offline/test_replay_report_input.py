from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools/ioctl_capture/replay_diff.py"


class ReplayReportInputTests(unittest.TestCase):
    def test_diff_and_score_do_not_overwrite_capture_inputs(self):
        main = runpy.run_path(str(SCRIPT))["main"]
        metrics = {"payload_checked_steps": 0, "status_match_rate_pct": 100}
        with TemporaryDirectory() as tmp:
            golden, candidate, alias = (Path(tmp) / name for name in ("golden", "candidate", "alias"))
            golden_bytes = json.dumps({"workloads": {"sample": []}}).encode()
            candidate_bytes = b"synthetic capture"
            golden.write_bytes(golden_bytes)
            candidate.write_bytes(candidate_bytes)
            alias.hardlink_to(candidate)
            for args in (["diff", str(golden), "sample", str(candidate)],
                         ["score", str(golden), f"sample:{candidate}"]):
                for output in (golden, candidate, alias):
                    with (self.subTest(mode=args[0], output=output.name),
                          patch.dict(main.__globals__, load_raw=lambda *a, **k: [],
                                     load_field_masks=lambda _: {},
                                     analyze_workload=lambda *a, **k: ([], metrics)),
                          redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors):
                        self.assertEqual(main([*args, "--json-report", str(output)]), 2)
                    self.assertIn("--json-report would overwrite input", errors.getvalue())
                    self.assertEqual(golden.read_bytes(), golden_bytes)
                    self.assertEqual(candidate.read_bytes(), candidate_bytes)
