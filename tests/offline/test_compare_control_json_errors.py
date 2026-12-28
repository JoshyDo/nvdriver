from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/compare_software_controls.py"


class ControlJSONErrors(unittest.TestCase):
    def test_invalid_utf8_identifies_input_and_preserves_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original, rust, report = (root / name for name in ("original.json", "rust.json", "report.json"))
            original.write_bytes(b'{"records":[]}')
            rust.write_bytes(b'{"records":["\xff"]}')
            report.write_bytes(b"previous report\n")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--original", str(original),
                 "--rust", str(rust), "--out", str(report)],
                capture_output=True, text=True, timeout=10,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertIn(f"{rust}: invalid UTF-8 at byte offset 13:", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(report.read_bytes(), b"previous report\n")

    def test_truncated_last_line_identifies_the_input_and_preserves_report(self):
        for malformed_arm in ("original", "rust"):
            with self.subTest(arm=malformed_arm), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                inputs = {arm: root / f"{arm}.json" for arm in ("original", "rust")}
                for path in inputs.values():
                    path.write_text('{"records": []}\n', encoding="utf-8")
                inputs[malformed_arm].write_text('{\n  "records": [\n    "unfinished', encoding="utf-8")
                report = root / "report.json"
                report.write_text("previous report\n", encoding="utf-8")
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "--original", str(inputs["original"]),
                     "--rust", str(inputs["rust"]), "--out", str(report)],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn(f"{inputs[malformed_arm]}:3:5: Unterminated string", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(report.read_text(encoding="utf-8"), "previous report\n")
