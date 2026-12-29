import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from driver_bench import load_capture


class BenchmarkCaptureEncodingTests(unittest.TestCase):
    def test_utf8_labels_are_read_independently_of_default_encoding(self):
        raw = '{"driver": {"device_name": "Test GPU®"}}'.encode("utf-8")
        path = Mock()
        path.read_text.side_effect = lambda *, encoding="ascii": raw.decode(encoding)
        self.assertEqual(load_capture(path)["driver"]["device_name"], "Test GPU®")
        path.read_text.assert_called_once_with(encoding="utf-8")
