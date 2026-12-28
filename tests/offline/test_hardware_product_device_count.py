import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]


class HardwareProductDeviceCountTests(unittest.TestCase):
    def test_device_count_uses_pci_ids_rather_than_hex_spellings(self):
        source = (ROOT / "tools/generate_hardware.py").read_text()
        tree = ast.parse(source)
        # Evaluate only the pure predicate, without running the generator.
        predicate = next(
            node.test for node in tree.body
            if isinstance(node, ast.If)
            and "unexpected product or device ID count" in ast.get_source_segment(source, node)
        )
        rejects = compile(ast.Expression(predicate), "<product device count>", "eval")
        for count, expected in ((450, False), (449, True)):
            with self.subTest(count=count):
                ids = [f"0x{i:04X}" for i in range(count)] + ["0x000a"]
                ids += ["0x0000"] * (1129 - len(ids))
                rows = [{"devid": device, "name": "Shared product name"} for device in ids]
                self.assertEqual(eval(rejects, {"rows": rows}), expected)


if __name__ == "__main__":
    unittest.main()
