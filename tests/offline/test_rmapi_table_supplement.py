import unittest

from tools.generate_rmapi_tables import render_table


class SupplementalMethodsTest(unittest.TestCase):
    def test_new_descriptor_is_counted_once_and_scoped_to_its_class(self):
        data = {
            "class_defs": [
                {"name": name, "classId": class_id, "ancestors": []}
                for name, class_id in (("Base", 1), ("Other", 2))
            ],
            "methods": [[0x101, "_nv000001rm", 8, 0, 4, "Base", "existing"]],
        }
        added = (2, 0x101, 16, 0, 8, 2)
        text, method_count, class_count = render_table(data, (added, added))
        self.assertEqual((method_count, class_count), (2, 2))
        self.assertEqual(text.count("m(0x1, 0x101, 0x8, 0, 4, 1)"), 1)
        self.assertEqual(text.count("m(0x2, 0x101, 0x10, 0, 8, 2)"), 1)
        self.assertEqual(len(data["methods"]), 1)

        with self.assertRaisesRegex(ValueError, "conflicting supplemental control descriptor 0x2/0x101"):
            render_table(data, (added, (*added[:-1], 3)))
