import contextlib
import hashlib
import io
import json
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]


class HardwareGeneratorOutputTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.tool = root / "tools/generate_hardware.py"
        self.tool.parent.mkdir()
        shutil.copyfile(ROOT / "tools/generate_hardware.py", self.tool)
        self.fixtures = root / "abi/hardware"
        self.fixtures.mkdir(parents=True)
        self.dest = root / "src/nvidia/src/hardware/generated.rs"
        self.dest.parent.mkdir(parents=True)
        self.dest.write_text("previous output\n")

    def generate(self, chip_source):
        files = {
            "product-matrix.json": json.dumps({"rows": [
                {"devid": hex(i % 450), "name": "Fixture", "kernel_route": "open_only"}
                for i in range(1129)
            ]}),
            "pci-blacklist.json": json.dumps([
                {"device": 1, "subvendor": 0, "subdevice": 0, "branch": 0}
            ] * 1388),
            "chip-tuples.json": chip_source,
        }
        for name, content in files.items():
            (self.fixtures / name).write_text(content)
        (self.fixtures / "provenance.json").write_text(json.dumps({
            "original_elf_sha256": "5269a23ffba19a17fe16f076463e7ad4151254659441d1711bee6c6221ff6f4b",
            "fixtures": {
                name: hashlib.sha256(content.encode()).hexdigest() for name, content in files.items()
            },
        }))
        with patch.object(sys, "argv", [str(self.tool)]), contextlib.redirect_stdout(io.StringIO()):
            runpy.run_path(str(self.tool))

    def test_invalid_last_source_preserves_previous_output(self):
        with self.assertRaises(json.JSONDecodeError):
            self.generate('{"tuples": [')
        self.assertEqual(self.dest.read_text(), "previous output\n")
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    def test_partial_write_preserves_previous_output(self):
        write_text = Path.write_text

        def partial_write(path, data, *args, **kwargs):
            if path.name == self.dest.name:
                write_text(path, data[:16], *args, **kwargs)
                raise OSError("synthetic write failure")
            return write_text(path, data, *args, **kwargs)

        chips = json.dumps({"tuples": [{"architecture": 0, "implementation": 0, "soc_combined": 0}] * 113})
        with patch.object(Path, "write_text", partial_write):
            with self.assertRaisesRegex(OSError, "synthetic write failure"):
                self.generate(chips)
        self.assertEqual(self.dest.read_text(), "previous output\n")
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

        self.dest.chmod(0o640)
        self.generate(chips)
        self.assertTrue(self.dest.read_text().endswith("];\n"))
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o640)
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])


if __name__ == "__main__":
    unittest.main()
