"""Ensure the codegen report describes one object during a concurrent rebuild."""

import contextlib
import hashlib
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "tools/check_native_codegen.py"


class ReportTests(unittest.TestCase):
    def test_missing_inspection_output_fails_despite_present_entrypoint(self):
        main = runpy.run_path(str(SCRIPT))["main"]
        outputs = {
            ("objdump", "-drC"): "0000 <constructor>:\n   0: c3 ret\n",
            ("readelf", "-rW"): "There are no relocations in this file.\n",
            ("readelf", "-SW"): "Section Headers:\n",
            ("nm", "--defined-only"): "00000000 T AUDIT_ROOT\n",
        }
        with tempfile.TemporaryDirectory() as directory:
            obj = Path(directory) / "audit.o"
            obj.write_bytes(b"synthetic object")
            report = obj.with_suffix(".json")
            for missing in list(outputs)[:3]:
                with self.subTest(missing=missing), contextlib.redirect_stdout(io.StringIO()), \
                        patch.object(subprocess, "check_output", side_effect=lambda args, **kw:
                                     " \n" if args[:2] == missing else outputs.get(args[:2], "")):
                    with self.assertRaises(SystemExit) as result:
                        main(["--object", str(obj), "--report", str(report), "--entrypoint", "AUDIT_ROOT"])
                    self.assertEqual(result.exception.code, 1)
                    checks = json.loads(report.read_text())["checks"]
                    self.assertFalse(checks["binutils_output_present"])
                    self.assertTrue(checks["actual_constructor_and_payload_roots_present"])

    def test_binutils_and_digest_use_the_same_object(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "audit.o"
            report = root / "report.json"
            submitted = b"first audit object"
            original.write_bytes(submitted)
            inspected = []

            def binutils(args, **kwargs):
                inspected.append(Path(args[-1]).read_bytes())
                if len(inspected) == 1:
                    rebuilt = root / "rebuilt.o"
                    rebuilt.write_bytes(b"replacement audit object")
                    rebuilt.replace(original)
                if args[:2] == ("nm", "--defined-only"):
                    return "00000000 T AUDIT_ROOT\n"
                if args[0] == "objdump":
                    return "0000 <constructor>:\n   0: c3 ret\n"
                if args[:2] == ("readelf", "-rW"):
                    return "There are no relocations in this file.\n"
                if args[:2] == ("readelf", "-SW"):
                    return "Section Headers:\n"
                return ""

            with (
                patch.object(sys, "argv", [str(SCRIPT), "--object", str(original),
                                           "--report", str(report), "--entrypoint", "AUDIT_ROOT"]),
                patch.object(subprocess, "check_output", side_effect=binutils),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path(str(SCRIPT), run_name="__main__")

            evidence = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(result.exception.code, 0)
            self.assertEqual(evidence["object_sha256"], hashlib.sha256(submitted).hexdigest())
            self.assertEqual(inspected, [submitted] * 5)
            self.assertEqual(original.read_bytes(), b"replacement audit object")


if __name__ == "__main__":
    unittest.main()
