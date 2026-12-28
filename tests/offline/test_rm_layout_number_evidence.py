import contextlib
import io
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


class NumberEvidenceTests(unittest.TestCase):
    def test_conflicting_numeric_records_cannot_replace_missing_evidence(self):
        script = Path(__file__).resolve().parents[2] / "tools/diff_rm_layouts.py"
        collect = runpy.run_path(str(script))["collect"]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            collect.__globals__, probe=lambda _: "", build=lambda *_: None, TYPES=[],
        ):
            root = Path(tmp)
            for first, second in (("undefined", "5"), ("5", "undefined")):
                reply = subprocess.CompletedProcess([], 0, f"OPTIONAL {first}\nOPTIONAL {second}\n")
                with self.subTest(first=first), patch.object(subprocess, "run", return_value=reply) as run:
                    with self.assertRaisesRegex(SystemExit, "580: conflicting numeric probe values for OPTIONAL"):
                        collect(root, root, "580")
                    run.assert_called_once()

    def test_only_decimal_probe_values_are_measurements(self):
        script = Path(__file__).resolve().parents[2] / "tools/diff_rm_layouts.py"
        main = runpy.run_path(str(script))["main"]
        for value, expected, label in (
            (None, 1, "MISSING"), ("", 1, "MISSING"), ("-", 1, "MISSING"), ("-1", 0, "same"),
        ):
            with self.subTest(value=value), patch.object(
                sys, "argv", [script.name, "--root580", "old", "--root615", "new"]
            ), patch.dict(
                main.__globals__, KERNEL_TYPES=[], NUMBERS=["COMMAND"],
                checkout_release=lambda root, *_: Path(root),
                collect=lambda *_: ({} if value is None else {"COMMAND": value}, {}),
            ), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(), expected)
                self.assertIn(f"{label}  COMMAND:", output.getvalue())
