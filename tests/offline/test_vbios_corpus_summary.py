import contextlib
import io
import json
from pathlib import Path
import runpy
import struct
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/vbios_corpus_check.py"
main = runpy.run_path(str(SCRIPT))["main"]


class CorpusSummaryTests(unittest.TestCase):
    def test_empty_check_selection_does_not_report_success(self):
        for checks in (",", "dcb"):
            with self.subTest(checks=checks), contextlib.redirect_stderr(io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as error:
                    main(["unused", "--checks", checks, "--no-parser"])
                self.assertEqual(error.exception.code, 2)
                self.assertIn("select at least one enabled check", stderr.getvalue())

    def test_skipped_files_and_duplicate_check_do_not_inflate_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus = root / "corpus"
            corpus.mkdir()
            image = bytearray(512)
            image[:2] = b"\x55\xaa"
            struct.pack_into("<H", image, 0x18, 0x20)
            struct.pack_into("<4sHH", image, 0x20, b"PCIR", 0x10DE, 0x1380)
            (corpus / "synthetic.rom").write_bytes(image)
            (corpus / "empty.rom").touch()
            report_path = root / "report.json"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main([
                    str(corpus), "--checks", "isbn,isbn,dcb", "--no-parser",
                    "--json", str(report_path),
                ]), 0)
            report = json.loads(report_path.read_text())
        self.assertEqual(report["checks"], ["isbn"])
        self.assertEqual(report["corpus"]["images"], 1)
        self.assertEqual(sum(report["corpus"]["skipped_files"].values()), 1)
        self.assertEqual(sum(report["summary"]["isbn"].values()), 1)
