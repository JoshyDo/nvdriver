# SPDX-License-Identifier: MIT
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from identity import binding, normalize_bdf, reported_bdf

class Tests(unittest.TestCase):
    def test_bdf(self):
        self.assertEqual(normalize_bdf("00000000:0D:00.0"),"0000:0d:00.0")
    def test_invalid(self):
        for v in ("../../foo","00010000:00:00.0","0000:00:ff.0","0000:00:00.8"):
            with self.assertRaises(ValueError): normalize_bdf(v)
    def test_report(self):
        self.assertEqual(reported_bdf("pci_bdf=0000:0D:00.0\ninfo"),"0000:0d:00.0")
        with self.assertRaises(ValueError): reported_bdf("")
        with self.assertRaises(ValueError): reported_bdf("pci_bdf=0000:0d:00.0\npci_bdf=0000:0d:00.0")
        with self.assertRaises(ValueError): reported_bdf("pci_bdf=0000:0d:00.0\npci_bdf=0000:0e:00.0")

    def test_binding_requires_complete_pci_ids(self):
        bdf = "0000:0d:00.0"
        with TemporaryDirectory() as directory:
            root = Path(directory)
            device = root / bdf
            device.mkdir()
            driver = root / "nvidia_rs"
            driver.mkdir()
            (device / "driver").symlink_to(driver)
            for field, value in {
                "vendor": "0x10de", "device": "0x1234",
                "subsystem_vendor": "0x4321", "subsystem_device": "0x5678",
            }.items():
                (device / field).write_text(value + "\n")

            first = binding(bdf, root)
            self.assertEqual(binding("00000000:0D:00.0", root), first)
            subsystem = device / "subsystem_device"
            subsystem.write_text("0x9876\n")
            self.assertNotEqual(binding(bdf, root), first)
            for invalid in (" \n", "unknown", "0x10000"):
                with self.subTest(value=invalid):
                    subsystem.write_text(invalid)
                    with self.assertRaisesRegex(ValueError, "invalid PCI identity field subsystem_device"):
                        binding(bdf, root)
            subsystem.unlink()
            with self.assertRaises(FileNotFoundError):
                binding(bdf, root)
