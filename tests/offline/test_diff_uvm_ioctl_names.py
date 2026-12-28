import contextlib
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import diff_uvm_ioctls as diff  # noqa: E402


class IoctlNameDiffTests(unittest.TestCase):
    def test_same_opcode_with_different_names_is_not_shared(self):
        older = ({"UVM_OLD": "7", "UVM_REMOVED": "8"}, {})
        newer = ({"UVM_NEW": "7", "UVM_ADDED": "9"}, {})
        with (
            patch.object(diff, "checkout_release", side_effect=lambda root, *_: Path(root)),
            patch.object(diff, "collect", side_effect=[older, newer]),
            patch.object(sys, "argv", ["diff", "--root580", "older", "--root615", "newer"]),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(diff.main(), 1)
        lines = [line.split() for line in output.getvalue().splitlines()]
        self.assertCountEqual(lines[:-1], [
            ["only580", "0x00000007", "UVM_OLD"],
            ["only615", "0x00000007", "UVM_NEW"],
            ["only580", "0x00000008", "UVM_REMOVED"],
            ["only615", "0x00000009", "UVM_ADDED"],
        ])
        self.assertEqual(lines[-1], ["4", "difference(s)"])
