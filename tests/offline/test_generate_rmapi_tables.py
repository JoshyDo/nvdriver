import unittest

from tools.generate_rmapi_tables import render_table


class RmapiTableRenderTests(unittest.TestCase):
    def test_empty_tables_have_zero_lengths_and_no_rows(self):
        text, method_count, class_count = render_table({"class_defs": [], "methods": []})
        self.assertEqual((method_count, class_count), (0, 0))
        self.assertIn("pub static METHODS: [ControlMethod; 0] = [\n];", text)
        self.assertIn("pub static ANCESTORS: [(u32, &[u32]); 0] = [\n];", text)

    def test_sparse_tables_count_rows_and_sort_keys(self):
        data = {
            "class_defs": [
                {"name": "High", "classId": 0x900, "ancestors": [0x100, 0x10]},
                {"name": "Low", "classId": 0x10, "ancestors": []},
                {"name": "Middle", "classId": 0x100, "ancestors": [0x10]},
            ],
            "methods": [
                [0x2, "_nv000001rm", 0, 0, 4, "High", "high"],
                [0x900, "_nv000002rm", 0, 0, 8, "Low", "last"],
                [0x10, "_nv000003rm", 0, 0, 0, "Low", "first"],
            ],
        }
        text, method_count, class_count = render_table(data)
        self.assertEqual((method_count, class_count), (3, 3))
        self.assertIn(
            "pub static METHODS: [ControlMethod; 3] = [\n"
            "    m(0x10, 0x10, 0x0, 0, 0, 3),\n"
            "    m(0x10, 0x900, 0x0, 0, 8, 2),\n"
            "    m(0x900, 0x2, 0x0, 0, 4, 1),\n];", text,
        )
        self.assertIn(
            "pub static ANCESTORS: [(u32, &[u32]); 3] = [\n"
            "    (0x10, &[]),\n"
            "    (0x100, &[0x10]),\n"
            "    (0x900, &[0x100, 0x10]),\n];", text,
        )
