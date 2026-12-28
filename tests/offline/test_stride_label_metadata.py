from pathlib import Path
import runpy
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/compare_stride_sweeps.py"
tool = runpy.run_path(str(SCRIPT))


class LabelMetadataTests(unittest.TestCase):
    def test_label_text_does_not_override_clock_metadata(self):
        label = "trial sm_mhz_before=500"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sweep.csv"
            path.write_text(
                f"# label={label}\n# sm_mhz_before=1500\n"
                "section,span_bytes,stride_bytes,mreads_per_s\n"
                "sweep,1024,64,1\n# sm_mhz_after=1500\n",
                encoding="utf-8",
            )
            header, _, _ = tool["load"](path)
        self.assertEqual(tool["clocks"](header), (1500.0, 1500.0))
        self.assertEqual(header["label"], label)
