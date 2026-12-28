import contextlib
import io
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "bench_control_lookup.py"


class ControlLookupBenchmarkJsonTests(unittest.TestCase):
    def test_nonfinite_raw_sample_prevents_invalid_json(self):
        main = runpy.run_path(str(SCRIPT))["main"]
        cases = "first early_7 early_15 early_31 middle last miss mixed".split()
        rows = "".join(
            f"{name},{pair},10,{'NaN' if name == 'mixed' and pair == 5 else '12'},42\n"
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
            with self.assertRaisesRegex(ValueError, "Out of range float"):
                main()
        self.assertEqual(stdout.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
