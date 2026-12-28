"""Verify Kepler table indexes and incomplete rows with synthetic data."""

import unittest
from unittest.mock import patch

from tools import generate_kepler470_rm_tables as generator


class TableMappingTests(unittest.TestCase):
    def setUp(self):
        counts = dict(
            internal_class_definitions=2, exported_methods=3,
            distinct_method_ids=3, exporting_class_definitions=2, resource_records=2,
        )
        expected_counts = patch.object(generator, "EXPECTED_COUNTS", counts)
        expected_counts.start()
        self.addCleanup(expected_counts.stop)
        self.data = {"classes": [
            self.make_class(2, 10, [5]),
            self.make_class(1, 20, [9, 3]),
        ]}

    @staticmethod
    def make_class(internal_id, external_id, method_ids):
        return dict(
            internal_class_id=internal_id, class_def_offset=0, object_size=8,
            external_class_ids=[external_id], create=None, destructor=None, ancestors=[],
            exported_methods=[
                dict(id=mid, flags=0, access=0, parameter_size=0, handler=None, handler_address=0)
                for mid in method_ids
            ],
        )

    def test_indexes_point_to_their_sorted_rows(self):
        tables = generator.build_tables(self.data)
        self.assertEqual(
            [(row["internal_class_id"], row["first_method"], row["method_count"])
             for row in tables["classes"]],
            [(1, 0, 2), (2, 2, 1)],
        )
        self.assertEqual([(row["class"], row["id"]) for row in tables["methods"]],
                         [(1, 3), (1, 9), (2, 5)])
        self.assertEqual(tables["external"], [(10, 1), (20, 0)])
        self.assertEqual(tables["by_id"], [0, 2, 1])

    def test_missing_method_id_is_reported_before_sorting(self):
        del self.data["classes"][1]["exported_methods"][1]["id"]
        with self.assertRaisesRegex(generator.GenerationError, "method missing 'id' in class 0x1"):
            generator.build_tables(self.data)

    def test_missing_method_row_is_rejected(self):
        self.data["classes"][1]["exported_methods"].pop()
        with self.assertRaisesRegex(generator.GenerationError, "2 methods, expected 3"):
            generator.build_tables(self.data)
