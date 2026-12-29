import json
from pathlib import Path
import runpy
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class TimerReaErrorEnvelopeTests(unittest.TestCase):
    def test_provenance_rejects_error_before_reading_payload(self):
        symbol = "_nv005825rm"
        fixture = ROOT / "reports" / "timer-timeout-provenance-rea" / f"{symbol}.rea.json"
        raw = json.loads(fixture.read_text(encoding="utf-8"))
        evidence = runpy.run_path(str(ROOT / "tools/timer-timeout-provenance-report.py"))["evidence"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / fixture.name
            evidence.__globals__["REA"] = root
            raw.pop("isError", None)
            path.write_text(json.dumps(raw), encoding="utf-8")
            historical = evidence(symbol)
            raw["isError"] = False
            path.write_text(json.dumps(raw), encoding="utf-8")
            self.assertEqual(evidence(symbol), historical)
            raw["isError"] = True
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaises(SystemExit) as caught:
                evidence(symbol)
            self.assertEqual(str(caught.exception), f"REA reported an error in {path}")

    def test_live_timer_rejects_error_before_reading_payload(self):
        main = runpy.run_path(str(ROOT / "tools/check_original_live_timer_init.py"))["main"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("before.json", "after.json", "perf-script.txt", "perf-dump.txt", "perf.data"):
                (root / name).write_text("{}", encoding="utf-8")
            path = root / "rea-capture.json"
            path.write_text(json.dumps({"isError": True, "structuredContent": {"normalized_result": {}}}),
                            encoding="utf-8")
            with self.assertRaises(SystemExit) as caught:
                main([directory])
            self.assertEqual(str(caught.exception), f"REA reported an error in {path}")
