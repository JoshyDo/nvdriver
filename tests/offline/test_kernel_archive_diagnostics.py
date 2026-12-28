import contextlib
import io
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch


class KernelArchiveDiagnosticTests(unittest.TestCase):
    def test_cli_reports_input_errors_without_replacing_destination(self):
        script = Path(__file__).resolve().parents[2] / "tools/prepare_kernel_archive.py"
        main = runpy.run_path(str(script))["main"]
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.a"
            destination = Path(tmp) / "prepared.a"
            destination.write_bytes(b"previous archive")
            for error in ("source archive not found", "unrecognised nm archive output"):
                with self.subTest(error=error), patch.object(
                    sys, "argv", [script.name, str(source), str(destination)]
                ), patch("subprocess.check_output", return_value="invalid listing\n") as inspect, \
                        contextlib.redirect_stderr(io.StringIO()) as stderr:
                    with self.assertRaises(SystemExit) as result:
                        main()
                    self.assertEqual(result.exception.code, 1)
                    self.assertIn(f"{script.name}: {error}", stderr.getvalue())
                    self.assertEqual(destination.read_bytes(), b"previous archive")
                    if not source.exists():
                        inspect.assert_not_called()
                        source.touch()
