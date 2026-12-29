import io
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch


TOOL = Path(__file__).resolve().parents[2] / "tools/compare_stride_sweeps.py"
load = runpy.run_path(str(TOOL))["load"]


class StrideCaptureTests(unittest.TestCase):
    def test_concatenated_runs_are_not_pooled(self):
        def capture(clock, rate):
            return (
                f"# tool=cuda_stride_sweep version=1\n# sm_mhz_before={clock}\n"
                "section,span_bytes,stride_bytes,mreads_per_s\n"
                f"sweep,1024,64,{rate}\n# sm_mhz_after={clock}\n# complete=1\n"
            )

        first = capture(400, 10)
        with patch("builtins.open", return_value=io.StringIO(first)):
            self.assertEqual(load("capture.csv")[1], {(1024, 64): 10.0})
        with (patch("builtins.open", return_value=io.StringIO(first + capture(800, 30))),
              self.assertRaisesRegex(ValueError, "capture.csv: expected one stride sweep capture")):
            load("capture.csv")
