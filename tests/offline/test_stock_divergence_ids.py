"""Each SD number in docs/STOCK_DIVERGENCES.md names one entry (AGENTS.md 1.4)."""
import re
import unittest
from collections import Counter
from pathlib import Path

LEDGER = Path(__file__).resolve().parents[2] / "docs/STOCK_DIVERGENCES.md"
HEADING = re.compile(r"^#+[ \t]+SD-(\d+)\b", re.MULTILINE)


def duplicate_ids(text):
    ids = [int(number) for number in HEADING.findall(text)]
    if not ids:
        raise ValueError("no SD-<n> headings found")
    return sorted(number for number, count in Counter(ids).items() if count > 1)


class StockDivergenceIds(unittest.TestCase):
    def test_ledger_ids_are_unique(self):
        duplicates = duplicate_ids(LEDGER.read_text(encoding="utf-8"))
        self.assertEqual(duplicates, [], "SD numbers used by more than one heading")

    def test_duplicates_are_found_in_both_heading_styles(self):
        colon, dash = "### SD-9001: a\n", "### SD-9001 \u2014 b\n"
        for text in (colon + colon, dash + dash, colon + dash):
            with self.subTest(text=text):
                self.assertEqual(duplicate_ids(text), [9001])
        self.assertEqual(duplicate_ids(colon + "### SD-900 \u2014 c\nSee SD-9001.\n"), [])

    def test_a_ledger_without_headings_is_refused(self):
        for text in ("", "SD-9001: not a heading\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                duplicate_ids(text)


if __name__ == "__main__":
    unittest.main()
