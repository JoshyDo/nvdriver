import importlib.util
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[2] / "tools/extract_gv100_gr_netlist.py"
SPEC = importlib.util.spec_from_file_location("extract_netlist", SCRIPT)
netlist = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(netlist)


class NetlistTests(unittest.TestCase):
    def test_record_bounds_and_file_assignment(self):
        start = 8 + 38 * 12
        data = (struct.pack("<II", 17, 38)
                + struct.pack("<III", 99, 2, start + 2)
                + struct.pack("<III", 42, 2, start) * 37
                + b"abCD")
        for truncated, message in (
            (data[:7], "truncated netlist header"),
            (data[:start - 1], "unexpected netlist header"),
            (data[:-1], "netlist record 0 out of bounds"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(SystemExit, message):
                netlist.parse_records(truncated, [])

        with tempfile.TemporaryDirectory() as tmp:
            first, second = (Path(tmp) / name for name in ("first.bin", "second.bin"))
            first.write_bytes(b"ab")
            second.write_bytes(b"CD")
            word, records = netlist.parse_records(data, [first, second])
        self.assertEqual((word, len(records)), (17, 38))
        self.assertEqual(
            [(r["id"], r["offset"], r["exact_whole_installed_file_matches"]) for r in records[:2]],
            [(99, start + 2, [str(second)]), (42, start, [str(first)])],
        )

    def test_missing_rodata_and_truncated_descriptor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "reports").mkdir()
            (root / "reports/native-gr-hal-selection.json").write_text(json.dumps({
                "cases": [{"methods": [{"offset": "0x12b8", "symbol": "_nv032830rm"}]}],
            }))
            elf = mock.Mock()
            elf.section_data.return_value = b""
            with mock.patch.multiple(netlist, ROOT=root, find_rm_object=mock.DEFAULT,
                                     verify_rm_object_sha256=mock.DEFAULT):
                with mock.patch.object(netlist.Elf64Relocatable, "from_path", return_value=elf):
                    elf.section_index.side_effect = SystemExit("ELF missing required section '.rodata'")
                    with self.assertRaisesRegex(SystemExit, "missing required section"):
                        netlist.main()
                    elf.section_index.assert_called_once_with(".rodata")
                    elf.section_index.side_effect = None
                    with self.assertRaisesRegex(SystemExit, "truncated netlist descriptor"):
                        netlist.main()
