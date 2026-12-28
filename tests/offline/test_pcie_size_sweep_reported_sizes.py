import importlib.util
from pathlib import Path
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/pcie_size_sweep.py"
SPEC = importlib.util.spec_from_file_location("pcie_size_sweep", SCRIPT)
sweep = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sweep)


def capture(size):
    return {"transfer_evidence": {
        "pci_bdf": "synthetic", "boot_id_sha256": "synthetic",
        "round_trip_verified": True, "d2d_verified": True,
        "phases": [{"name": name, "bytes_per_copy": size, "samples": [{"elapsed_s": 2e-6}]}
                   for name in ("h2d", "d2h", "d2d")],
    }}


class ReportedSizesTest(unittest.TestCase):
    def test_missing_or_non_integer_byte_count_is_rejected(self):
        for value in (None, 4.0, "4 KiB", 8):
            def malformed(size):
                record = capture(size)
                phase = record["transfer_evidence"]["phases"][0]
                if value is None:
                    del phase["bytes_per_copy"]
                else:
                    phase["bytes_per_copy"] = value
                return record

            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "invalid sample size"):
                sweep.sweep([4, 8, 12], 2, malformed)

    def test_duplicate_phase_is_rejected_but_repeat_measurements_are_valid(self):
        def duplicate(size):
            record = capture(size)
            phases = record["transfer_evidence"]["phases"]
            phases.append(phases[0])
            return record

        with self.assertRaisesRegex(ValueError, "invalid phases"):
            sweep.sweep([4, 8, 12], 2, duplicate)
        result = sweep.sweep([4, 8, 12], 2, capture)
        self.assertEqual(len(result["raw"]), 6)
        self.assertAlmostEqual(result["summary"][0]["median_wall_us"], 2)
        self.assertAlmostEqual(result["summary"][0]["payload_GBps"], 0.002)
