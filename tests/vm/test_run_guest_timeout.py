import contextlib
import io
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class GuestTimeoutTests(unittest.TestCase):
    def test_timeout_preserves_partial_streams_and_cannot_pass_validation(self):
        script = Path(__file__).resolve().parents[2] / "tools/vm/run_guest.py"
        run_guest = runpy.run_path(str(script))["run_guest"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "target/vm"
            for path in (output / "initramfs.cpio.gz", output / "vmlinuz",
                         root / "target/vm-module/nv_rs_edu_test.ko"):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"synthetic")
            stdout = b'NV_RS_VM_PASS {"checks":144}\r\npartial \xff\n'
            stderr = b"synthetic stderr\n"
            timeout = subprocess.TimeoutExpired(["mock-guest"], 90, output=stdout, stderr=stderr)
            with (
                patch.dict(run_guest.__globals__, qemu_command=lambda: ["mock-guest"],
                           validate_guest_results=lambda *_: [], validate_gp100_result=lambda *_: []),
                patch.dict("os.environ", NV_RS_VM_RAM_MB="1024"),
                patch.object(subprocess, "run", side_effect=timeout) as launch,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(run_guest(root, output, SimpleNamespace(iommu=False)), 1)
            launch.assert_called_once()
            reports = root / "reports"
            self.assertEqual((reports / "vm-adapter-serial.log").read_bytes(),
                             (stdout + stderr).decode("utf-8", errors="replace").encode("utf-8"))
            report = json.loads((reports / "vm-adapter-validation.json").read_text())
            self.assertIs(report["passed"], False)
            self.assertIs(report["timeout"], True)
            self.assertIsNone(report["exit_code"])
            self.assertEqual(report["guest_results"], [{"checks": 144}])
            self.assertEqual(report["validation_errors"], [])
