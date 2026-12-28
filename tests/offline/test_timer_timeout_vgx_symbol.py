from pathlib import Path
import runpy
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[2] / "tools/timer-timeout-vgx-evidence.py"
symbol = runpy.run_path(str(SCRIPT))["symbol"]


class VgxSymbolTest(unittest.TestCase):
    def test_requires_exact_symbol_name(self):
        path = mock.Mock(spec=Path)
        path.read_bytes.return_value = b"abc"
        name = "synthetic_timer"
        similar = [(f"{name}.cold", 0, 0, 1), (f"other_{name}", 0, 1, 1)]
        sections = [(".text", (0, 1, 0, 0, 0))]
        with mock.patch.dict(symbol.__globals__, {
            "_parse_elf64": mock.Mock(return_value=(sections, {".symtab": 1})),
            "_load_symbols": mock.Mock(side_effect=[similar, [*similar, (name, 0, 2, 1)]]),
        }):
            with self.assertRaises(SystemExit) as missing:
                symbol(path, name)
            self.assertEqual(str(missing.exception), f"symbol {name!r} not found in {path}")
            self.assertEqual(symbol(path, name)["bytes"], "63")
