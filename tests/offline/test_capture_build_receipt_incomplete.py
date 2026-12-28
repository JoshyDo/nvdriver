"""Check that capture rejects missing evidence without running build commands."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from capture_build_receipt import CHECKS, capture, pin  # noqa: E402


class IncompleteBuildReceiptTests(unittest.TestCase):
    def test_blank_build_information_and_git_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            commit = "a" * 40
            artifacts = {name: name for name in
                         ("module", "rust_object", "audit", "build_log", "kernel_config")}
            for name in artifacts:
                (root / name).write_text("synthetic evidence")
            (root / "audit").write_text(json.dumps({
                "passed": True,
                "module_checks_run": True,
                "checks": dict.fromkeys(CHECKS, True),
                "module_sha256": pin(root, "module")["sha256"],
                "object_sha256": pin(root, "rust_object")["sha256"],
            }))
            source = [str(root), "", commit, "b" * 40]
            metadata = {"name": "nvidia_rs", "vermagic": "fixture SMP", "alias": ""}
            with patch("capture_build_receipt.module_metadata", return_value=metadata), \
                 patch("capture_build_receipt.subprocess.check_output") as command:
                command.side_effect = source * 2
                self.assertEqual(capture(root, root, commit, "fixture", artifacts)["kernel"], "fixture")

                for name in ("build_log", "kernel_config"):
                    with self.subTest(artifact=name):
                        (root / name).write_text(" \t\r\n")
                        command.side_effect = source * 2
                        with self.assertRaisesRegex(ValueError, "blank build artifact: " + name):
                            capture(root, root, commit, "fixture", artifacts)
                        (root / name).write_text("synthetic evidence")

                command.side_effect = source + [subprocess.CalledProcessError(1, "git")]
                with self.assertRaises(subprocess.CalledProcessError):
                    capture(root, root, commit, "fixture", artifacts)
