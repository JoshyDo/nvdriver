import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from driver_bench import report_overwrites_input


class ReportInputAliasTests(unittest.TestCase):
    def test_existing_output_alias_is_rejected_even_with_different_resolved_spelling(self):
        source = Mock()
        source.resolve.return_value = Path("share/RESULT.JSON")
        markdown = Mock()
        markdown.resolve.return_value = Path("share/report.md")
        markdown.exists.return_value = False
        output = Mock()
        output.resolve.return_value = Path("share/result.json")
        output.exists.return_value = True
        output.samefile.return_value = True

        self.assertTrue(report_overwrites_input([source], [markdown, output]))
        output.samefile.assert_called_once_with(source)
        markdown.samefile.assert_not_called()
        output.samefile.return_value = False
        self.assertFalse(report_overwrites_input([source], [markdown, output]))
