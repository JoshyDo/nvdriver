"""Use invented rows to verify Rust time literals and vector retention."""

import importlib.util
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "tools/timer-alarm-vectors.py"
SPEC = importlib.util.spec_from_file_location("timer_alarm_vectors", SCRIPT)
vectors = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vectors)


def row(deadline, times):
    return {
        "input": dict(
            kind="alarm", deadline=deadline, flags=0, gpu908=0, disabled=0,
            countdown=0, policy="valid", times=times, pending=[0, 1],
        ),
        "events": [["time", 0], ["pending", 1]],
        "status": None,
    }


class TimerAlarmVectorTests(unittest.TestCase):
    def test_preserves_time_bounds_and_every_vector_in_order(self):
        maximum = (1 << 64) - 1
        rendered = vectors.render_vectors({"cases": [row(0, [0, maximum]), row(maximum, [5])]})
        entries = [line for line in rendered.splitlines() if line.startswith("Vector {")]
        self.assertEqual(len(entries), 2)
        self.assertIn("deadline:0,", entries[0])
        self.assertIn(f"times:&[0,{maximum}],pending:&[0,1],events:&[&[3,0],&[4,1]]", entries[0])
        self.assertIn(f"deadline:{maximum},", entries[1])
        self.assertIn("times:&[5]", entries[1])

    def test_rejects_unrepresentable_time_values(self):
        for value in (-1, 1 << 64, 1.5, True):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, r"input\.deadline"):
                    vectors.render_vectors({"cases": [row(value, [0])]})
                with self.assertRaisesRegex(ValueError, r"input\.times\[1\]"):
                    vectors.render_vectors({"cases": [row(0, [0, value])]})
