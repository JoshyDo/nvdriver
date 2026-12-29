import contextlib
import io
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "bench_control_lookup.py"


class ControlLookupBenchmarkJsonTests(unittest.TestCase):
    def test_nonfinite_derived_ratio_prevents_invalid_json(self):
        self.assert_no_report(("1e-300", "1e300"), "Out of range float", whole_case=True)

    def test_zero_raw_sample_prevents_a_latency_comparison(self):
        for sample in (("0.0000", "12"), ("10", "0.0000")):
            with self.subTest(sample=sample):
                self.assert_no_report(sample, r"mixed.*pair 5.*positive")

    def assert_no_report(self, sample, message, *, whole_case=False):
        main = runpy.run_path(str(SCRIPT))["main"]
        cases = "first early_7 early_15 early_31 middle last miss mixed".split()
        rows = "".join(
            f"{name},{pair},{','.join(sample) if name == 'mixed' and (whole_case or pair == 5) else '10,12'},42\n"
            for name in cases for pair in range(9)
        )

        def fake_output(command, **kwargs):
            if command[:2] == ["git", "show"]:
                return b"fixture"
            if command[0] in ("git", "rustc"):
                return "synthetic"
            return rows

        stdout = io.StringIO()
        with (
            patch.object(sys, "argv", [str(SCRIPT), "synthetic", "--no-affinity"]),
            patch("subprocess.check_output", side_effect=fake_output),
            patch("pathlib.Path.read_bytes", return_value=b"fixture"),
            patch.dict(main.__globals__, {
                "linear_baseline": lambda _: True,
                "run_in_process_group": lambda *args, **kwargs: None,
                "cpu_model": lambda: "synthetic CPU",
            }),
            contextlib.redirect_stdout(stdout),
        ):
            with self.assertRaisesRegex(ValueError, message):
                main()
        self.assertEqual(stdout.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
