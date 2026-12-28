import contextlib
import io
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "bench_control_lookup.py"


class ControlLookupBenchmarkChecksumTests(unittest.TestCase):
    def test_inconsistent_checksum_prevents_a_report(self):
        bench = runpy.run_path(str(SCRIPT))["main"]
        rows = [
            f"{name},{pair},10,12,{99 if name == 'mixed' and pair == 5 else checksum}\n"
            for name, checksum in (
                ("first", 1), ("early_7", 2), ("early_15", 3), ("early_31", 4),
                ("middle", 5), ("last", 6), ("miss", 0), ("mixed", 7),
            )
            for pair in range(9)
        ]

        def fake_output(command, **kwargs):
            if command[:2] == ["git", "show"]:
                return b"fixture"
            if command[0] in ("git", "rustc"):
                return "synthetic"
            return "".join(rows)

        stdout = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(sys, "argv", [str(SCRIPT), "synthetic", "--no-affinity"]))
            stack.enter_context(patch("subprocess.check_output", side_effect=fake_output))
            stack.enter_context(patch("pathlib.Path.read_bytes", return_value=b"fixture"))
            stack.enter_context(patch.dict(bench.__globals__, {
                "linear_baseline": lambda _: True,
                "run_in_process_group": lambda *a, **k: None,
                "cpu_model": lambda: "synthetic CPU",
            }))
            stack.enter_context(contextlib.redirect_stdout(stdout))
            with self.assertRaisesRegex(ValueError, "mixed.*checksum changed"):
                bench()
        self.assertEqual(stdout.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
