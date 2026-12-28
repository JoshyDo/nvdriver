import contextlib
import io
import json
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "bench_hardware_index.py"


class HardwareIndexNegativeTimingTests(unittest.TestCase):
    def run_report(self, candidate_sample):
        main = runpy.run_path(str(SCRIPT))["main"]
        stdout = io.StringIO()

        def fake_output(command, **kwargs):
            if command[:2] == ["git", "show"]:
                return b"fixture"
            if command[0] in ("git", "rustc"):
                return "synthetic"
            sample = candidate_sample if Path(command[0]).parent.name == "candidate" else "1"
            return f"{sample}\n" * 11

        with (
            patch.object(sys, "argv", [str(SCRIPT), "baseline", "--pairs", "1"]),
            patch("subprocess.check_output", side_effect=fake_output),
            patch.object(Path, "read_bytes", return_value=b"fixture"),
            patch("platform.platform", return_value="synthetic host"),
            patch("os.sched_getaffinity", return_value={9, 17}, create=True),
            patch("os.sched_setaffinity", create=True) as pin,
            patch.dict(main.__globals__, run_in_process_group=lambda *args, **kwargs: None),
            contextlib.redirect_stdout(stdout),
        ):
            try:
                main()
            except ValueError:
                self.assertEqual(stdout.getvalue(), "")
                raise
        report = json.loads(stdout.getvalue())
        pin.assert_called_once_with(0, {9})
        self.assertEqual(report["cpu"], 9)
        self.assertEqual(report["host"], "synthetic host")
        return report

    def test_negative_elapsed_time_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "candidate product case 0 pair 1: negative timing"):
            self.run_report("-1")

    def test_zero_elapsed_time_is_accepted(self):
        report = self.run_report("0")
        self.assertEqual(report["cases"][0]["summary"]["candidate"]["median_ns"], 0)


if __name__ == "__main__":
    unittest.main()
