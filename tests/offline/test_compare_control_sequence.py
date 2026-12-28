from pathlib import Path
import runpy
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/compare_software_controls.py"
compare = runpy.run_path(str(SCRIPT))["compare_records"]
WRAPPER = "00" * 8 + "01000000" + "00" * 20
FIRST = {
    "label": "repeated control", "request": "0xc020462a",
    "input_top": WRAPPER, "response": WRAPPER,
    "linux_errno": 0, "status": 0, "payload": "01",
}
SECOND = {**FIRST, "payload": "02"}


class ControlSequenceTests(unittest.TestCase):
    def test_boolean_status_cannot_match_integer_status(self):
        for field, issue in (("linux_errno", "Linux errno"), ("status", "NV status")):
            invalid = {**FIRST, field: False}
            for old, new in ((FIRST, invalid), (invalid, FIRST)):
                with self.subTest(field=field, old=old):
                    case, = compare({"records": [old]}, {"records": [new]})
                    self.assertFalse(case["passed"])
                    self.assertEqual(case["issues"], [f"{issue} must be an integer"])

    def test_same_control_number_is_compared_at_each_position(self):
        original = {"records": [FIRST, SECOND]}
        matching = compare(original, {"records": [FIRST, SECOND]})
        self.assertEqual([case["passed"] for case in matching], [True, True])

        swapped = compare(original, {"records": [SECOND, FIRST]})
        self.assertEqual([case["issues"] for case in swapped],
                         [["normalized output payload differs"]] * 2)

    def test_extra_identical_repetition_is_rejected_on_either_side(self):
        short = {"records": [FIRST, SECOND]}
        long = {"records": [FIRST, SECOND, SECOND]}
        for original, candidate in ((short, long), (long, short)):
            with self.assertRaisesRegex(SystemExit, "Request sequence lengths differ"):
                compare(original, candidate)
