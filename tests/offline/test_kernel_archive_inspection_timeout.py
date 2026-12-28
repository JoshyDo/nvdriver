import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class ArchiveInspectionTimeoutTests(unittest.TestCase):
    def test_partial_member_listing_on_timeout_is_not_published(self):
        script = Path(__file__).resolve().parents[2] / "tools/prepare_kernel_archive.py"
        prepare = runpy.run_path(str(script))["prepare"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.a"
            destination = root / "prepared.a"
            source.write_bytes(b"synthetic new archive")
            destination.write_bytes(b"synthetic existing archive")
            timeout = subprocess.TimeoutExpired(
                ["ar", "t", str(source)], 60, output=b"keep.o\n"
            )
            with patch.object(subprocess, "check_output", side_effect=["", timeout]), \
                    patch.object(subprocess, "run") as modify:
                with self.assertRaises(subprocess.TimeoutExpired) as caught:
                    prepare(source, destination)
                self.assertIs(caught.exception, timeout)
                modify.assert_not_called()
            self.assertEqual(destination.read_bytes(), b"synthetic existing archive")
            self.assertEqual(set(root.iterdir()), {source, destination})
