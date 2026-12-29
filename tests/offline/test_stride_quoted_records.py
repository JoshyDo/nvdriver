import contextlib
import io
from pathlib import Path
import runpy
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/compare_stride_sweeps.py"
main = runpy.run_path(str(SCRIPT))["main"]


class QuotedRecordsTests(unittest.TestCase):
    def test_error_reports_physical_line_in_second_input(self):
        prefix = (
            "# label=synthetic\n"
            "section,span_bytes,stride_bytes,rep,mreads_per_s,annotation\n"
            'sweep,1024,64,0,12.5,"first\n'
            'second"\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            a, b = (Path(tmp) / name for name in ("a.csv", "b.csv"))
            a.write_text(prefix)
            b.write_text(prefix + 'sweep,1024,64,1,13.5,"bad"junk\n')
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(main([str(a), str(b)]), 2)
            self.assertEqual(stderr.getvalue(), f"error: {b}:5: ',' expected after '\"'\n")

    def test_unclosed_optional_field_aborts_comparison(self):
        header = "section,span_bytes,stride_bytes,rep,mreads_per_s,annotation\n"
        row = 'sweep,1024,64,0,12.5,"GPU, synthetic'
        with tempfile.TemporaryDirectory() as tmp:
            a, b, out = (Path(tmp) / name for name in ("a.csv", "b.csv", "out.csv"))
            a.write_text(header + row + '"\n')
            b.write_text(header + row + "\n")
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(main([str(a), str(b), "--csv", str(out)]), 2)
            self.assertIn("unexpected end of data", stderr.getvalue())
            self.assertFalse(out.exists())
