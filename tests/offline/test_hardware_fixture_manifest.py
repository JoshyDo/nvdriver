import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class HardwareFixtureManifestTests(unittest.TestCase):
    def test_consumed_fixtures_must_all_have_digests(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tool = root / "tools/generate_hardware.py"
            tool.parent.mkdir()
            shutil.copyfile(ROOT / "tools/generate_hardware.py", tool)
            fixtures = root / "abi/hardware"
            fixtures.mkdir(parents=True)
            destination = root / "src/nvidia/src/hardware/generated.rs"
            destination.parent.mkdir(parents=True)

            rows = [
                {"devid": hex(i % 450), "name": "Same name", "kernel_route": "open_only"}
                for i in range(1129)
            ]
            legacy = [{"device": "0x1", "subvendor": "0", "subdevice": "0", "branch": "0"}]
            chip = {"architecture": "0", "implementation": "0", "soc_combined": "0"}
            files = {
                "product-matrix.json": {"rows": rows},
                "pci-blacklist.json": legacy * 1388,
                "chip-tuples.json": {"tuples": [chip] * 113},
            }
            digests = {}
            for name, value in files.items():
                data = json.dumps(value).encode()
                (fixtures / name).write_bytes(data)
                digests[name] = hashlib.sha256(data).hexdigest()

            provenance = {
                "original_elf_sha256": "5269a23ffba19a17fe16f076463e7ad4151254659441d1711bee6c6221ff6f4b",
                "fixtures": digests.copy(),
            }
            manifest = fixtures / "provenance.json"
            command = [sys.executable, "-O", str(tool)]
            manifest.write_text(json.dumps(provenance))
            subprocess.run(command, check=True, capture_output=True, timeout=30)
            original = destination.read_bytes()

            for name in files:
                with self.subTest(name=name):
                    provenance["fixtures"] = {key: value for key, value in digests.items() if key != name}
                    manifest.write_text(json.dumps(provenance))
                    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"missing fixture digest: {name}", result.stderr)
                    self.assertEqual(destination.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
