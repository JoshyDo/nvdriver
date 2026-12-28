import contextlib
import io
from pathlib import Path
import runpy
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/compare_stride_sweeps.py"
main = runpy.run_path(str(SCRIPT))["main"]


class ExtraFieldsTests(unittest.TestCase):
    def test_extra_values_cannot_pass_as_a_matched_measurement(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b, out = (Path(tmp) / name for name in ("a.csv", "b.csv", "result.csv"))
            header = "section,span_bytes,stride_bytes,mreads_per_s\n"
            a.write_text(header + "sweep,1024,64,1\n")
            b.write_text(header + "sweep,1024,64,1,25\n")
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(main([str(a), str(b), "--csv", str(out), "--expect-min-ratio", "1"]), 2)
            self.assertIn(f"{b}: sweep row has extra CSV fields for pair (1024, 64)", stderr.getvalue())
            self.assertFalse(out.exists())
