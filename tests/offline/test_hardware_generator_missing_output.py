import hashlib
import json
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]


class HardwareGeneratorMissingOutputTests(unittest.TestCase):
    def test_check_reports_existing_output_errors_without_writing(self):
        self.check_output_cases((("stale", None), ("unreadable", PermissionError("synthetic read denied"))))

    def test_check_reports_missing_output_without_creating_it(self):
        self.check_output_cases((("missing", None),))

    def check_output_cases(self, cases):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tool = root / "tools/generate_hardware.py"
            tool.parent.mkdir()
            shutil.copyfile(ROOT / "tools/generate_hardware.py", tool)
            fixtures = root / "abi/hardware"
            fixtures.mkdir(parents=True)
            rows = [
                {"devid": hex(i % 450), "name": "Fixture", "kernel_route": "open_only"}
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

            dest = root / "src/nvidia/src/hardware/generated.rs"
            for diagnosis, error in cases:
                with self.subTest(diagnosis=diagnosis):
                    if diagnosis != "missing":
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_text("stale fixture output\n")
                    before = {path: path.read_bytes() if path.is_file() else None for path in root.rglob("*")}
                    read_text = Path.read_text

                    def read(path, *args, **kwargs):
                        if path == dest.resolve() and error is not None:
                            raise error
                        return read_text(path, *args, **kwargs)

                    message = f"generated hardware tables {diagnosis}: generated.rs"
                    if error is not None:
                        message += f": {error}"
                    try:
                        with (
                            patch.object(sys, "argv", [str(tool), "--check"]),
                            patch.object(Path, "read_text", read),
                            patch.object(Path, "write_text", side_effect=AssertionError("unexpected write")),
                            patch("os.replace", side_effect=AssertionError("unexpected replace")),
                        ):
                            with self.assertRaisesRegex(SystemExit, message):
                                runpy.run_path(str(tool))
                    finally:
                        after = {path: path.read_bytes() if path.is_file() else None for path in root.rglob("*")}
                        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
