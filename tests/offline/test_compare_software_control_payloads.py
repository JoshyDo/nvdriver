from pathlib import Path
import runpy
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/compare_software_controls.py"
compare = runpy.run_path(str(SCRIPT))["compare_records"]
RECORD = {
    "request": "0xc020462a", "label": "synthetic", "input_top": "00" * 32,
    "response": "00" * 32, "linux_errno": 0, "status": 0,
}


class PayloadPresenceTests(unittest.TestCase):
    def test_present_empty_payload_is_not_missing(self):
        for field, direction in (("input_payload", "input"), ("payload", "output")):
            empty = {**RECORD, field: ""}
            missing = {**RECORD, field: None}
            for old, new in ((empty, missing), (missing, empty)):
                with self.subTest(field=field, old=old[field]):
                    case, = compare({"records": [old]}, {"records": [new]})
                    self.assertFalse(case["passed"])
                    self.assertEqual(case["issues"], [f"{direction} payload presence differs"])

    def test_matching_empty_or_absent_payloads_still_pass(self):
        for old, new in ((RECORD, {**RECORD, "payload": None}),
                         ({**RECORD, "payload": ""}, {**RECORD, "payload": ""})):
            case, = compare({"records": [old]}, {"records": [new]})
            self.assertTrue(case["passed"], case)
