from pathlib import Path
import runpy
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "bench_control_lookup.py"
CPUINFO = """processor : 0
model name : First CPU

processor : 9
cpu model : Selected CPU

Hardware : Shared board
"""


class ControlLookupCpuModelTests(unittest.TestCase):
    def test_pinned_model_comes_from_selected_processor(self):
        cpu_model = runpy.run_path(str(SCRIPT))["cpu_model"]
        with patch.object(Path, "read_text", return_value=CPUINFO):
            self.assertEqual(cpu_model(), "First CPU")
            self.assertEqual(cpu_model(9), "Selected CPU")
            self.assertEqual(cpu_model(17), "unavailable")


if __name__ == "__main__":
    unittest.main()
