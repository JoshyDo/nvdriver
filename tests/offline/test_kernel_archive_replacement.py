import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class KernelArchiveReplacementTests(unittest.TestCase):
    def test_reprepare_replaces_members_removed_from_source(self):
        script = Path(__file__).resolve().parents[2] / "tools/prepare_kernel_archive.py"
        prepare = runpy.run_path(str(script))["prepare"]
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.a"
            destination = Path(tmp) / "prepared.a"

            def inspect(command, **_):
                if command[:2] == ["ar", "t"]:
                    return Path(command[-1]).read_text()
                self.assertEqual(command[0], "nm")
                return "".join(f"{source}[{member}]: synthetic T 0 1\n"
                               for member in source.read_text().splitlines())

            with patch("subprocess.check_output", side_effect=inspect), \
                    patch("subprocess.run") as modify:
                source.write_text("keep.o\nobsolete.o\n")
                prepare(source, destination)
                self.assertEqual(destination.read_text(), "keep.o\nobsolete.o\n")
                source.write_text("keep.o\n")
                prepare(source, destination)
                self.assertEqual(destination.read_text(), "keep.o\n")
                modify.assert_not_called()
