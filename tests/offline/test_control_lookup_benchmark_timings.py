import contextlib
import io
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "bench_control_lookup.py"


class ControlLookupBenchmarkTimingTests(unittest.TestCase):
    def test_invalid_timings_fail_before_printing(self):
        main = runpy.run_path(str(SCRIPT))["main"]
        for invalid in ("0", "-1", "NaN", "inf", "-inf"):
            for sample in ((invalid, "12"), ("10", invalid)):
                with self.subTest(sample=sample):
                    rows = "".join(
                        f"{name},{pair},{','.join(sample) if (name, pair) == ('mixed', 5) else '10,12'},42\n"
                        for name in "first early_7 early_15 early_31 middle last miss mixed".split()
                        for pair in range(9)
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
                        with self.assertRaisesRegex(ValueError, "invalid timing: mixed pair 5"):
                            main()
                    self.assertEqual(stdout.getvalue(), "")
