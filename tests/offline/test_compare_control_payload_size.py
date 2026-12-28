from pathlib import Path
import runpy
import struct
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/compare_software_controls.py"
compare = runpy.run_path(str(SCRIPT))["compare_records"]


class ControlPayloadSizeTests(unittest.TestCase):
    def test_equal_payloads_do_not_hide_truncation(self):
        for field in ("input_payload", "payload"):
            with self.subTest(field=field):
                result = self.compare_payloads(**{field: "00" * 15})
                self.assertFalse(result["passed"])
                self.assertEqual(result["issues"], [
                    f"{arm} {field} shorter than declared control size 16"
                    for arm in ("original", "rust")
                ])

    def test_backing_buffer_can_match_or_exceed_the_declared_size(self):
        for size in (0, 15, 16, 17, 32):
            with self.subTest(size=size):
                self.assertTrue(self.compare_payloads(size=size)["passed"])

    @staticmethod
    def compare_payloads(size=16, **overrides):
        wrapper = struct.pack("<IIIIQII", 1, 1, 0xd02, 0, 0x1000, size, 0).hex()
        row = dict(request="0xc020462a", label="synthetic", input_top=wrapper,
                   response=wrapper, input_payload="00" * 32, payload="00" * 32,
                   status=0, linux_errno=0)
        row.update(overrides)
        case, = compare({"records": [row]}, {"records": [row]})
        return case
