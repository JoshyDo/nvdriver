import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from driver_bench import sharing_header


class FieldReportCountersTests(unittest.TestCase):
    def test_numeric_zero_is_shown_in_public_header(self):
        run = {
            "driver": {
                "module": "nvdriver", "nvrm_version": None, "device_name": "Test GPU",
                "module_version": None, "architecture": "unknown", "compute_capability": None,
                "vram_bytes": 0, "pci_device_id": None, "distro": None,
                "distro_version": None, "kernel": "test", "cuda_driver_api": 0,
                "gpu_state": "unknown",
            },
            "tool": {"version": None, "git_commit": None},
            "settings": {"repetitions": 1, "timeout_s": 1},
            "metrics": {},
        }
        header = sharing_header([run])
        self.assertIn("(unknown, 0 MiB)", header)
        self.assertIn("CUDA driver API 0", header)
