from pathlib import Path
import runpy
import struct
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/gpu_generate_register_policy_oracle.py"
load_symbols = runpy.run_path(str(SCRIPT))["load_symbols"]


def section(kind, offset, size, entry_size):
    return ("", (0, kind, 0, 0, offset, size, 0, 0, 0, entry_size))


class RegisterOracleSymbolsTest(unittest.TestCase):
    def test_unnamed_symbols_keep_their_indices(self):
        raw = struct.pack("<IBBHQQ", 0, 0, 0, 0, 0, 0)
        raw += struct.pack("<IBBHQQ", 0, 0, 0, 3, 42, 0)
        self.assertEqual(load_symbols(raw, [section(2, 0, 48, 24)], 0), [(0, 0), (3, 42)])

    def test_direct_and_extended_indices_preserve_symbol_order(self):
        raw = struct.pack("<IBBHQQ", 0, 0, 0, 3, 10, 0)
        raw += struct.pack("<IBBHQQ", 0, 0, 0, 0xFFFF, 20, 0)
        raw += struct.pack("<II", 0, 4)
        sections = [section(2, 0, 48, 24), section(18, 48, 8, 4)]
        self.assertEqual(load_symbols(raw, sections, 0), [(3, 10), (4, 20)])
        with self.assertRaisesRegex(SystemExit, "multiple ELF extended symbol index tables"):
            load_symbols(raw, sections + [sections[1]], 0)
        with self.assertRaisesRegex(SystemExit, "invalid or truncated ELF extended symbol index table"):
            load_symbols(raw[:-1], sections, 0)
        with self.assertRaisesRegex(SystemExit, "missing extended index table"):
            load_symbols(raw, sections[:1], 0)

    def test_partial_symbol_record_is_not_silently_discarded(self):
        for raw_size, declared_size in ((25, 25), (47, 48)):
            with self.subTest(raw_size=raw_size, declared_size=declared_size):
                with self.assertRaisesRegex(SystemExit, "invalid or truncated ELF symbol table"):
                    load_symbols(bytes(raw_size), [section(2, 0, declared_size, 24)], 0)
