import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/compare_build_receipts.py"


class CompareBuildReceiptsTest(unittest.TestCase):
    def test_recorded_binary_digests(self):
        module = {"sha256": "a" * 64}
        rust_object = {"sha256": "b" * 64}
        with tempfile.TemporaryDirectory() as tmp:
            left = Path(tmp) / "left.json"
            right = Path(tmp) / "right.json"
            left.write_text(json.dumps({"schema": 1, "artifacts": {
                "module": module, "rust_object": rust_object,
            }}), encoding="utf-8")
            for artifacts, status, message in (
                ({"rust_object": rust_object, "module": module}, 0, "module: same recorded digest"),
                ({"module": rust_object, "rust_object": rust_object}, 1, "module: different recorded digest"),
                ({"rust_object": rust_object}, 2, "artifacts.module.sha256"),
                ({"module": module}, 2, "artifacts.rust_object.sha256"),
            ):
                with self.subTest(status=status, message=message):
                    right.write_text(json.dumps({"schema": 1, "artifacts": artifacts}), encoding="utf-8")
                    result = subprocess.run(
                        [sys.executable, str(SCRIPT), str(left), str(right)],
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, status, result.stderr)
                    if status == 2:
                        self.assertEqual(result.stdout, "")
                        self.assertIn(f"{right}: {message}", result.stderr)
                    else:
                        self.assertIn(message, result.stdout)
