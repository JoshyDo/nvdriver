from pathlib import Path
import re
import runpy
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[2] / "tools/gmc_facts.py"
tool = runpy.run_path(str(SCRIPT))
profile_values = tool["profile_values"]


class NumericCaptureTests(unittest.TestCase):
    def test_capture_parses_the_value_radix_and_a_decimal_shift(self):
        for token, base, expected in (("19", 10, 19), ("0x19", 16, 25)):
            with self.subTest(token=token):
                capture = re.fullmatch(r"(\w+)", token)
                shifted = re.fullmatch(r"(\w+) << (\d+)", f"{token} << 10")
                self.assertEqual(tool["_captured_value"](capture, base), expected)
                self.assertEqual(tool["_captured_value"](shifted, base), expected << 10)

    def test_profile_separates_numeric_values_from_missing_matches(self):
        rules = {
            "synthetic.decimal": ("numbers.h", r"DECIMAL (\d+)", 10),
            "synthetic.hex": ("numbers.h", r"HEX (0x[\da-f]+)", 16),
            "synthetic.missing": ("numbers.h", r"MISSING (\d+)", 10),
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "numbers.h").write_text("DECIMAL 19\nHEX 0x19\n/* MISSING 7 */\n")
            with mock.patch.dict(profile_values.__globals__, PROFILE_SOURCE_FACTS=rules):
                values, missing = profile_values(root, {}, "synthetic.")
        self.assertEqual(values, {"synthetic.decimal": 19, "synthetic.hex": 25})
        self.assertEqual(missing, {"synthetic.missing": r"numbers.h: /MISSING (\d+)/ not found"})
