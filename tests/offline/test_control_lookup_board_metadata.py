from pathlib import Path
import runpy
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "bench_control_lookup.py"


class ControlLookupBoardMetadataTests(unittest.TestCase):
    def test_board_identity_is_not_a_cpu_model(self):
        cpu_model = runpy.run_path(str(SCRIPT))["cpu_model"]
        cpuinfo = "processor : 8\nCPU part : 0xd03\n\nHardware : Synthetic ARM board\n"
        with (
            patch.object(Path, "read_text", return_value=cpuinfo),
            patch("platform.processor", return_value=""),
        ):
            self.assertEqual(cpu_model(), "unavailable")


if __name__ == "__main__":
    unittest.main()
