"""Exercise the kernel PMU cleanup bodies with scripted mapping ownership."""

from pathlib import Path
import unittest

if __package__:
    from ._pmu_bringup_harness import BRINGUP_RS, compile_and_run
else:
    from _pmu_bringup_harness import BRINGUP_RS, compile_and_run


class PmuMappingCleanupTests(unittest.TestCase):
    def test_mapping_cleanup_waits_for_confirmed_stop(self):
        source = BRINGUP_RS.read_text(encoding="utf-8")
        blocks = []
        outcome = "#[derive(Clone, Copy, Debug, PartialEq, Eq)]\nenum CleanupOutcome {"
        for marker in (outcome, "fn cleanup(", "fn retain_mappings("):
            start = source.index(marker)
            end = source.index("\n}", start) + 2
            blocks.append(source[start:end])
        fixture = Path(__file__).with_suffix(".rs").read_text(encoding="utf-8")
        compile_and_run(
            fixture.replace("/* PRODUCTION */", "\n\n".join(blocks)),
            "pmu_mapping_cleanup",
        )
