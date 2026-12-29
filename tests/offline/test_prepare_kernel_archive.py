from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[2] / "tools/prepare_kernel_archive.py"
prepare = runpy.run_path(str(SCRIPT))["prepare"]
BUILTIN = "compiler_builtins-test.o"


class PrepareArchiveTests(unittest.TestCase):
    def test_missing_source_preserves_existing_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            destination = root / "kernel.a"
            destination.write_bytes(b"previous")
            with mock.patch.object(subprocess, "check_output") as inspect:
                with self.assertRaises(FileNotFoundError):
                    prepare(root / "missing.a", destination)
                inspect.assert_not_called()
            self.assertEqual(destination.read_bytes(), b"previous")

    def test_only_complete_deletion_is_published(self):
        for outcome in ("failed", "no-op", "lost-member", "reordered", "complete"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source, destination = root / "source.a", root / "kernel.a"
                source.write_bytes(b"original")
                destination.write_bytes(b"previous")
                retained = "first.o\nsecond.o\n"
                before = BUILTIN + "\n" + retained
                after = {
                    "no-op": before,
                    "lost-member": "first.o\n",
                    "reordered": "second.o\nfirst.o\n",
                    "complete": retained,
                }.get(outcome)

                def delete(command, *, check, timeout):
                    self.assertTrue(check)
                    if outcome == "failed":
                        raise subprocess.CalledProcessError(1, command)
                    if outcome != "no-op":
                        Path(command[2]).write_bytes(b"edited")

                with mock.patch.object(subprocess, "check_output", side_effect=[
                    f"{source}[{BUILTIN}]: strlen T 0 1\n", before, after,
                ]), mock.patch.object(subprocess, "run", side_effect=delete):
                    if outcome == "complete":
                        prepare(source, destination)
                    else:
                        error = subprocess.CalledProcessError if outcome == "failed" else ValueError
                        with self.assertRaises(error):
                            prepare(source, destination)

                self.assertEqual(source.read_bytes(), b"original")
                self.assertEqual(destination.read_bytes(), b"edited" if outcome == "complete" else b"previous")
                self.assertEqual(set(root.iterdir()), {source, destination})
