import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from driver_profile import invariant_items, render_report


class InvariantReportOrderTests(unittest.TestCase):
    def test_nested_map_key_order_does_not_change_report(self):
        first = {"invariant_diffs": {
            "offset_b": {"release": 2, "nvdriver": 1},
            "offset_a": {"release": 4, "nvdriver": 3},
        }}
        second = {"invariant_diffs": {
            "offset_a": {"nvdriver": 3, "release": 4},
            "offset_b": {"nvdriver": 1, "release": 2},
        }}

        first_items = invariant_items(first)
        second_items = invariant_items(second)
        first_report = render_report("candidate", "base", first_items)
        self.assertIn("invariant:offset_a", first_report)
        self.assertLess(first_report.index("invariant:offset_a"), first_report.index("invariant:offset_b"))
        self.assertEqual(first_items, second_items)
        self.assertEqual(first_report, render_report("candidate", "base", second_items))
