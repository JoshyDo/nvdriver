from pathlib import Path
from unittest import mock
import runpy
import sys
import unittest


class ExportTableEndTests(unittest.TestCase):
    def test_last_export_must_fit_in_full(self):
        source = Path(__file__).resolve().parents[2] / "tools/decode_rmapi_tables.py"
        # The synthetic records need no ELF parsing, and CI does not install pyelftools,
        # so stub the imports that decode_rmapi_tables.py makes at module level.
        elftools = {name: mock.MagicMock() for name in
                    ("elftools", "elftools.elf", "elftools.elf.elffile", "elftools.elf.relocation")}
        with mock.patch.dict(sys.modules, elftools):
            obj_type = runpy.run_path(str(source))["Obj"]
        obj = obj_type.__new__(obj_type)
        obj.at = {}
        obj.secs = {".data": {}}
        for size in (32, 40):
            with self.subTest(record_size=size):
                obj.data = {".data": bytes(8 + 2 * size)}
                pointer = (".data", 8, "")
                self.assertEqual(obj.export_entries(".class", 0, 2, pointer, size),
                                 [(".data", 8), (".data", 8 + size)])
                obj.data[".data"] = obj.data[".data"][:-1]
                with self.assertRaisesRegex(SystemExit, "2 exported methods .* do not fit"):
                    obj.export_entries(".class", 0, 2, pointer, size)
