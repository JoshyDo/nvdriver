import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class HardwareGeneratorProductNameTests(unittest.TestCase):
    def _generate(self, root, products):
        tool = root / "tools/generate_hardware.py"
        tool.parent.mkdir()
        shutil.copyfile(ROOT / "tools/generate_hardware.py", tool)
        fixtures = root / "abi/hardware"
        fixtures.mkdir(parents=True)
        dest = root / "src/nvidia/src/hardware/generated.rs"
        dest.parent.mkdir(parents=True)
        rows = [
            {"devid": hex(i % 450), "name": products[i % len(products)], "kernel_route": "open_only"}
            for i in range(1129)
        ]
        inputs = {
            "product-matrix.json": {"rows": rows},
            "pci-blacklist.json": [
                {"device": 1, "subvendor": 0, "subdevice": 0, "branch": 0}
            ] * 1388,
            "chip-tuples.json": {
                "tuples": [{"architecture": 0, "implementation": 0, "soc_combined": 0}] * 113,
            },
        }
        digests = {}
        for name, value in inputs.items():
            data = json.dumps(value).encode()
            (fixtures / name).write_bytes(data)
            digests[name] = hashlib.sha256(data).hexdigest()
        (fixtures / "provenance.json").write_text(json.dumps({
            "original_elf_sha256": "5269a23ffba19a17fe16f076463e7ad4151254659441d1711bee6c6221ff6f4b",
            "fixtures": digests,
        }))

        result = subprocess.run([sys.executable, str(tool)], check=False, capture_output=True, timeout=30)
        return rows, dest, result

    def test_product_names_use_rust_string_escapes(self):
        names = {
            'GPU "Pro" \\ Edition': r'"GPU \"Pro\" \\ Edition"',
            "GPU É™ \U0001f680": r'"GPU \u{c9}\u{2122} \u{1f680}"',
            "GPU\tLine\nCR\r\x00\b\f": r'"GPU\tLine\nCR\r\u{0}\u{8}\u{c}"',
            r"GPU \u1234": r'"GPU \\u1234"',
        }
        with tempfile.TemporaryDirectory() as directory:
            rows, dest, result = self._generate(Path(directory), list(names))
            self.assertEqual(result.returncode, 0, result.stderr)
            rendered = [
                line.split(", name: ", 1)[1].rsplit(", route: ", 1)[0]
                for line in dest.read_text().splitlines() if line.startswith("Product {")
            ]
            self.assertEqual(len(rendered), len(rows))
            for literal, row in zip(rendered, rows):
                self.assertEqual(literal, names[row["name"]])

    def test_lone_surrogate_is_rejected_without_output(self):
        with tempfile.TemporaryDirectory() as directory:
            _, dest, result = self._generate(Path(directory), ["GPU \ud800"])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"lone surrogate", result.stderr)
            self.assertFalse(dest.exists())


if __name__ == "__main__":
    unittest.main()
