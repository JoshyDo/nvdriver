import contextlib
import hashlib
import io
import json
from pathlib import Path
import runpy
import struct
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[2] / "tools/gpu_error_policy_table.py"
main = runpy.run_path(str(SCRIPT))["main"]


class ErrorPolicyReportTests(unittest.TestCase):
    def test_equal_nonselected_group_numbers_keep_distinct_rows(self):
        rows = [(0, 0, 0, 0, 0, 0)] * 32
        rows[2] = (7, 1, 4, 0, 0, 0)
        rows[5] = (7, 2, 8, 0, 0, 0)
        rows[10] = (10, 0, 8, 3, 0, 0)
        relocation = struct.pack("<QQq", 0x5A, 1 << 32, 0)
        table = b"".join(struct.pack("<6I", *row) for row in rows)
        raw = relocation + table

        def header(offset, size, entry_size=0):
            return (0, 0, 0, 0, offset, size, 0, 0, 0, entry_size)

        sections = [
            (".symtab", header(0, 0)),
            (".rela.text", header(0, len(relocation), 24)),
            (".data", header(len(relocation), len(table))),
        ]
        symbols = [("_nv031134rm", 0, 0, 0, 0), ("synthetic_table", 2, 0, len(table), 0)]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "synthetic.bin"
            source.write_bytes(raw)
            with mock.patch.dict(main.__globals__, {
                "ROOT": root,
                "EXPECTED_SHA256": hashlib.sha256(raw).hexdigest(),
                "find_rm_object": mock.Mock(return_value=source),
                "parse_elf64": mock.Mock(return_value=(sections, {name: i for i, (name, _) in enumerate(sections)})),
                "load_symbols": mock.Mock(return_value=symbols),
            }), contextlib.redirect_stdout(io.StringIO()):
                main([])
            report = json.loads((root / "reports/gpu-gv100-error-policy-table.json").read_text())
        self.assertEqual(report["rows"], [list(row) for row in rows])
        self.assertEqual(report["selected_group"], 10)
        self.assertEqual(report["selected_row"], list(rows[10]))
