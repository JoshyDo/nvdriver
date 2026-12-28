import contextlib
import io
import json
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "bench_control_lookup.py"
CASES = ("first", "early_7", "early_15", "early_31", "middle", "last", "miss", "mixed")


class ControlLookupBenchmarkReportTests(unittest.TestCase):
    def test_report_requires_the_harness_cases_and_pairs(self):
        bench = runpy.run_path(str(SCRIPT))["main"]
        rows = [f"{case},{pair},10,12,42\n" for case in CASES for pair in range(9)]
        missing_pairs = "mixed.*expected pairs 0 through 8"
        for label, output, error in (
            ("complete", rows, None),
            ("missing pair", rows[:-1], missing_pairs),
            ("duplicate pair", [*rows[:-1], rows[-2]], missing_pairs),
            ("missing case", rows[:-9], missing_pairs),
            ("extra case", [*rows, "unknown,0,10,12,42\n"], "unexpected benchmark cases: unknown"),
        ):
            with self.subTest(label=label), contextlib.ExitStack() as stack:
                stdout = io.StringIO()
                stack.enter_context(contextlib.redirect_stdout(stdout))
                stack.enter_context(patch.object(sys, "argv", [str(SCRIPT), "synthetic", "--no-affinity"]))
                stack.enter_context(patch("pathlib.Path.read_bytes", return_value=b"fixture"))
                stack.enter_context(patch.dict(bench.__globals__, {
                    "linear_baseline": lambda _: True,
                    "run_in_process_group": lambda *a, **k: None,
                    "cpu_model": lambda: "synthetic CPU",
                }))

                def fake_output(command, **kwargs):
                    if command[:2] == ["git", "show"]:
                        return b"fixture"
                    if command[0] in ("git", "rustc"):
                        return "synthetic"
                    return "".join(output)

                stack.enter_context(patch("subprocess.check_output", side_effect=fake_output))
                if error is None:
                    bench()
                    results = json.loads(stdout.getvalue())["results"]
                    self.assertEqual(tuple(results), CASES)
                    self.assertEqual(results["mixed"]["candidate_median_ns"], 12.0)
                else:
                    with self.assertRaisesRegex(ValueError, error):
                        bench()
                    self.assertEqual(stdout.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
