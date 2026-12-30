"""Check the checked-in queue vectors without running the native oracle."""
from pathlib import Path
import re
import unittest


VECTORS = Path(__file__).resolve().parents[2] / "src/nvidia/src/uvm/r620_nonreplay_vectors.rs"


class QueueVectorTests(unittest.TestCase):
    def test_vectors_cover_queue_boundaries_without_missing_steps(self):
        source = VECTORS.read_text()
        cases = re.findall(r"^    \((\d+), QWRITES_(\d+), QSTEPS_(\d+)\),$", source, re.M)
        self.assertEqual(cases, [(str(capacity), str(i), str(i))
                                 for i, capacity in enumerate((2, 3, 5, 8, 64))])
        covered = set()
        for capacity, case, _ in cases:
            capacity = int(capacity)
            with self.subTest(capacity=capacity):
                steps = source.split(f"pub const QSTEPS_{case}: &[QStep] = &[\n", 1)[1].split("\n];", 1)[0]
                writes = source.split(f"pub const QWRITES_{case}: &[(u64, [u32; 8])] = &[\n",
                                      1)[1].split("\n];", 1)[0]
                self.assertEqual(len(steps.splitlines()), 60 if capacity < 8 else 120)
                previous_get = previous_put = write_cursor = 0
                for line in steps.splitlines():
                    match = re.fullmatch(
                        r"    QStep \{ push: (\d+), done: (\d+), first: (\d+), count: (\d+), "
                        r"get: (\d+), put: (\d+), popped: \[.*\] \},", line)
                    self.assertIsNotNone(match, line)
                    push, done, first, count, get, put = map(int, match.groups())
                    if push:
                        self.assertEqual((first, count), (write_cursor, done))
                        write_cursor += count
                        self.assertEqual(put, (previous_put + done) % capacity)
                        if done == 0:
                            covered.add("full")
                        elif done < push:
                            covered.add("partial push")
                        if done and previous_put + done >= capacity:
                            covered.add("put wrap")
                    else:
                        self.assertEqual(count, 0)
                        self.assertEqual(get, (previous_get + done) % capacity)
                        if done == 0:
                            covered.add("empty")
                        if done and previous_get + done >= capacity:
                            covered.add("get wrap")
                    self.assertLess(get, capacity)
                    self.assertLess(put, capacity)
                    previous_get, previous_put = get, put
                tuples = re.findall(r"^    \(\d+, \[(?:0x[0-9a-f]{8}, ){7}0x[0-9a-f]{8}\]\),$",
                                    writes, re.M)
                self.assertEqual(write_cursor, len(tuples))
        self.assertEqual(covered, {"full", "partial push", "empty", "put wrap", "get wrap"})
