import contextlib
import io
from pathlib import Path
import runpy
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/compare_stride_sweeps.py"
main = runpy.run_path(str(SCRIPT))["main"]


class RatioRangeTests(unittest.TestCase):
    def test_unrepresentable_ratio_is_rejected_before_reporting(self):
        for rate_a, rate_b in (("1e-300", "1e300"), ("1e300", "1e-300")):
            with self.subTest(a=rate_a, b=rate_b), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                a, b, csv_out = (root / name for name in ("a.csv", "b.csv", "report.csv"))
                for path, rate in ((a, rate_a), (b, rate_b)):
                    path.write_text(
                        "# reps=1\nsection,span_bytes,stride_bytes,rep,mreads_per_s\n"
                        f"sweep,1024,64,0,{rate}\n"
                    )
                stdout, stderr = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    self.assertEqual(main([str(a), str(b), "--csv", str(csv_out),
                                           "--expect-min-ratio", "1"]), 2)
                self.assertIn("B/A ratio out of range", stderr.getvalue())
                self.assertEqual(stdout.getvalue(), "")
                self.assertFalse(csv_out.exists())
