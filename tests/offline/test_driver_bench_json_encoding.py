import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from driver_bench import load_capture


class BenchmarkCaptureEncodingTests(unittest.TestCase):
    def test_invalid_json_identifies_the_capture_and_line(self):
        path = Mock()
        path.__str__ = Mock(return_value="captures/candidate.json")
        path.read_text.return_value = '{\n  "driver":\n}'
        with self.assertRaisesRegex(ValueError, r"captures/candidate\.json: .*line 3 column 1"):
            load_capture(path)

    def test_invalid_utf8_identifies_the_capture(self):
        path = Mock()
        path.__str__ = Mock(return_value="captures/candidate.json")
        path.read_text.side_effect = lambda *, encoding: b"\xff".decode(encoding)
        with self.assertRaisesRegex(ValueError, r"captures/candidate\.json: invalid UTF-8"):
            load_capture(path)

    def test_utf8_labels_are_read_independently_of_default_encoding(self):
        raw = '{"driver": {"device_name": "Test GPU®"}}'.encode("utf-8")
        path = Mock()
        path.read_text.side_effect = lambda *, encoding="ascii": raw.decode(encoding)
        self.assertEqual(load_capture(path)["driver"]["device_name"], "Test GPU®")
        path.read_text.assert_called_once_with(encoding="utf-8")
