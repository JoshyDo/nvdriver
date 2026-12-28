import contextlib
import io
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


main = runpy.run_path(str(
    Path(__file__).resolve().parents[2] / "tools/generate_rmapi_class_db.py"
))["main"]


class Gv100ClassDbTests(unittest.TestCase):
    def test_preserves_repeated_class_ids_and_rejects_missing_inventory(self):
        with TemporaryDirectory() as tmp:
            record = Path(tmp) / "record.txt"
            target = Path(tmp) / "class_db.rs"
            record.write_text("descriptors 97:22 98:0 97:11\n")
            with patch.dict(main.__globals__, TARGET=target), contextlib.redirect_stdout(io.StringIO()):
                main(["--record", str(record)])
                original = target.read_text()
                self.assertEqual(original.splitlines()[-5:], [
                    "pub static DESCRIPTORS: [(u32, u32); 3] = [",
                    "    (0x97, 0x22),",
                    "    (0x98, 0x0),",
                    "    (0x97, 0x11),",
                    "];",
                ])
                record.write_text("no descriptor inventory\n")
                with self.assertRaisesRegex(SystemExit, "no 'descriptors ' line"):
                    main(["--record", str(record)])
                self.assertEqual(target.read_text(), original)
