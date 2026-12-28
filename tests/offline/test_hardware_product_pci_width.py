import ast
import json
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]


class HardwareProductPciWidthTests(unittest.TestCase):
    def test_row_rendering_rejects_ids_that_do_not_fit_u16(self):
        source = (ROOT / "tools/generate_hardware.py").read_text()
        tree = ast.parse(source)
        loop = next(
            node for node in tree.body
            if isinstance(node, ast.For) and isinstance(node.iter, ast.Name) and node.iter.id == "rows"
        )
        render = compile(ast.Module(body=[loop], type_ignores=[]), "<product rendering>", "exec")
        row = dict(devid="0xffff", subvendorid="0x0000", subdevid="0xffff",
                   name="Fixture", kernel_route="open_only")

        def render_row(product):
            lines = []
            exec(render, {"rows": [product], "lines": lines, "q": json.dumps, "sys": sys})
            return lines[0]

        self.assertIn("device: 0xffff, subvendor: Some(0x0000), subdevice: Some(0xffff)", render_row(row))
        for field in ("devid", "subvendorid", "subdevid"):
            for value in ("0x10000", "-0x1"):
                with self.subTest(field=field, value=value):
                    with self.assertRaisesRegex(SystemExit, f"{field} outside u16 range"):
                        render_row(dict(row, **{field: value}))


if __name__ == "__main__":
    unittest.main()
