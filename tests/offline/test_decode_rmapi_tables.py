import runpy
from pathlib import Path
import struct
import unittest
from unittest.mock import patch


class DecodeRmapiTablesTests(unittest.TestCase):
    def test_parent_list_requires_an_in_bounds_terminator(self):
        source = Path(__file__).resolve().parents[2] / "tools/decode_rmapi_tables.py"
        decoder = runpy.run_path(str(source))
        decode = decoder["decode"]
        obj = decoder["Obj"].__new__(decoder["Obj"])
        obj.sha256 = "synthetic"
        obj.at = {}
        obj.secs = {name: {"sh_type": "SHT_PROGBITS"} for name in (".data", ".class", ".parents")}
        obj.data = {
            ".data": struct.pack("<II", 0x42, 0x12) + bytes(48),
            ".class": struct.pack("<II", 0x100, 0x12),
            ".parents": struct.pack("<II", 0x99, 0),
        }
        obj.rel = {".data": {8: (".class", 0, "")}}
        with patch.dict(decode.__globals__, Obj=lambda _: obj):
            self.assertEqual(decode("synthetic")["classes"][0]["parents"], [])
            obj.rel[".data"][0x18] = (".parents", 0, "")
            self.assertEqual(decode("synthetic")["classes"][0]["parents"], [0x99])
            # unpack_from accepts -4 as the last word, mistaking it for an empty list.
            obj.rel[".data"][0x18] = (".parents", -4, "")
            with self.assertRaisesRegex(SystemExit, "resource 0x42: parent list pointer outside"):
                decode("synthetic")
            obj.rel[".data"][0x18] = (".parents", 0, "")
            obj.data[".parents"] = struct.pack("<I", 0x99) + b"\x00"
            with self.assertRaisesRegex(SystemExit, "resource 0x42: unterminated parent list"):
                decode("synthetic")
