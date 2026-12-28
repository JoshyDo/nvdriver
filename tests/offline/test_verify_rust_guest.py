import contextlib
import io
import json
from pathlib import Path
from subprocess import CalledProcessError
import tempfile
import unittest
from unittest.mock import patch

from tools.vm import verify_rust_guest as verifier


class VerifyRustGuestTests(unittest.TestCase):
    def test_incomplete_symbol_output_and_late_probe_failure(self):
        symbol = "00000000 T vm_rust_backing"
        for nm_output, compiler_fails in ((symbol.rsplit(" ", 1)[-1], False), (symbol, True)):
            with self.subTest(nm_output=nm_output, compiler_fails=compiler_fails), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                artifacts = root / "target/vm-module"
                artifacts.mkdir(parents=True)
                for name in ("rust_backing.o_binary", "nv_rs_edu_test.ko"):
                    (artifacts / name).write_bytes(b"synthetic")
                compiler = root / "rustc"
                compiler.write_bytes(b"synthetic")
                (root / ".config").write_text("CONFIG_64BIT=y\n")
                report_path = root / "reports/vm-rust-object-validation.json"
                version = CalledProcessError(1, [str(compiler), "-vV"]) if compiler_fails else "synthetic rustc"
                stdout = io.StringIO()
                with (
                    patch.object(verifier, "R", root),
                    patch.object(verifier, "resolve_rustc", return_value=compiler),
                    patch.object(verifier.subprocess, "check_output",
                                 side_effect=["", "", "", nm_output, version]) as run,
                    patch.dict("os.environ", {"KERNEL_OUTPUT": str(root)}),
                    contextlib.redirect_stdout(stdout),
                ):
                    if compiler_fails:
                        with self.assertRaises(CalledProcessError):
                            verifier.main([])
                        self.assertFalse(report_path.exists())
                        self.assertEqual(stdout.getvalue(), "")
                    else:
                        self.assertEqual(verifier.main([]), 1)
                        report = json.loads(report_path.read_text())
                        self.assertFalse(report["checks"]["entrypoint_present"])
                        self.assertFalse(report["passed"])
                    self.assertEqual(run.call_args.args[0], (str(compiler), "-vV"))
