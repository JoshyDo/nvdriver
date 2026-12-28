from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch


class RmLayoutConflictTests(unittest.TestCase):
    def test_conflicting_gdb_records_cannot_replace_the_first(self):
        source = Path(__file__).resolve().parents[2] / "tools/diff_rm_layouts.py"
        collect = runpy.run_path(str(source))["collect"]
        first = "/* 0 | 4 */ int flags;"
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            collect.__globals__, TYPES=[("first", "Example"), ("second", "Example")],
            probe=lambda _: "", build=lambda *_: None,
        ):
            root = Path(tmp)
            for other in ("  /* 0 | 4 */   int flags;", "/* 4 | 4 */ int flags;"):
                with self.subTest(other=other), patch.object(subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 0, ""),
                    subprocess.CompletedProcess([], 0, f"@@Example\n{first}\n@@Example\n{other}\n"),
                ]):
                    if other.strip().startswith("/* 0"):
                        self.assertEqual(collect(root, root, "580")[1], {"Example": first})
                    else:
                        with self.assertRaisesRegex(SystemExit, "580: conflicting gdb layouts for Example"):
                            collect(root, root, "580")
