from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from generate_device_names import model, rust_str


class DeviceNameGeneratorTests(unittest.TestCase):
    def test_exact_lookup_uses_both_subsystem_ids(self):
        rows = [
            (0x1234, 0, 0, "Generic"),
            (0x1234, 1, 2, 'Board "A"'),
            (0x1234, 1, 3, "Board B"),
            (0x1234, 4, 2, "Board C"),
        ]
        for vendor, device, expected in (
            (1, 2, 'Board "A"'),
            (1, 3, "Board B"),
            (4, 2, "Board C"),
            (4, 3, "Generic"),
        ):
            with self.subTest(vendor=vendor, device=device):
                self.assertEqual(model(rows, 0x1234, vendor, device), expected)

    def test_rust_literal_escapes_quotes_and_backslashes(self):
        self.assertEqual(rust_str(r'Board \"A"+'), r'"Board \\\"A\"+"')
        with self.assertRaisesRegex(RuntimeError, "non-printable name"):
            rust_str("Board\nA")
