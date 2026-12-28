from pathlib import Path
import runpy
import sys
from types import ModuleType
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[2] / "tools/verify_generation_readiness.py"
with mock.patch.dict(sys.modules, {"generation_integration": ModuleType("generation_integration")}):
    fixture_counters = runpy.run_path(str(SCRIPT))["fixture_counters"]


def counter_line(contracts, selectors, callbacks, baseline):
    return (
        f"generated contracts={contracts}, reused subsystem selectors={selectors}, "
        f"simulated lifecycle callbacks={callbacks}, unchanged historical route selections={baseline}"
    )


class FixtureCounterTests(unittest.TestCase):
    def test_missing_counter_report_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "missing measured Rust fixture counters"):
            fixture_counters("")

    def test_contradictory_counter_reports_are_rejected(self):
        for counts in ((0, 6, 4, 1024), (7, 5, 4, 1024), (7, 6, 3, 1024), (7, 6, 4, 0)):
            with self.subTest(counts=counts), self.assertRaisesRegex(RuntimeError, "inconsistent"):
                fixture_counters(counter_line(*counts))

    def test_complete_counter_report_is_preserved(self):
        self.assertEqual(fixture_counters(counter_line(7, 6, 4, 2048)), (7, 6, 4, 2048))
