import struct
import sys
import unittest
from unittest.mock import Mock, patch

from tools import inspect_native_gr_selection as gr


class GrSelectionDiagnosticTests(unittest.TestCase):
    def test_missing_and_conflicting_selections_have_distinct_diagnostics(self):
        address = gr.TEXT + 8
        empty = bytes(0x45F8)
        selected = struct.pack("<Q", address) + empty[8:]
        for reads, diagnostic in (
            ((empty, empty), "Expected 633 selected GR HAL methods, got 0"),
            ((empty, selected), "Selected GR HAL methods varied with initial object fill"),
        ):
            with self.subTest(diagnostic=diagnostic):
                emulator = Mock()
                emulator.reg_read.return_value = gr.STOP
                emulator.mem_read.side_effect = reads
                unicorn = Mock(Uc=Mock(return_value=emulator))
                root = Mock()
                with (
                    patch.dict(sys.modules, {"unicorn": unicorn, "unicorn.x86_const": Mock()}),
                    patch.object(gr, "_discover_rm_object"),
                    patch.object(gr, "load_relocated_gr_hal",
                                 return_value=(0, [], b"text", b"ro", {address: "synthetic"})),
                    patch.object(gr, "ROOT", root),
                    self.assertRaisesRegex(SystemExit, diagnostic),
                ):
                    gr.main(["--check"])
                self.assertEqual(root.mock_calls, [])
