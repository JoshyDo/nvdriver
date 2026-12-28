import contextlib
import io
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from types import ModuleType
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools/gpu_hal_stub_bodies.py"
main = runpy.run_path(str(SCRIPT))["main"]


class SharedTargetTests(unittest.TestCase):
    def test_shared_function_is_classified_once_but_counted_in_every_slot(self):
        unicorn = ModuleType("unicorn")
        unicorn.UC_ARCH_X86 = unicorn.UC_MODE_64 = 0
        unicorn.UC_HOOK_MEM_READ, unicorn.UC_HOOK_MEM_WRITE = 1, 2
        unicorn.UcError = RuntimeError
        cpu = Mock()
        cpu.reg_read.side_effect = [main.__globals__["STOP"], 42] * 2
        unicorn.Uc = Mock(return_value=cpu)
        registers = ModuleType("unicorn.x86_const")
        for index, name in enumerate(("R8", "R9", "RAX", "RCX", "RDI", "RDX", "RIP", "RSI", "RSP")):
            setattr(registers, f"UC_X86_REG_{name}", index)

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            reports = root / "reports"
            reports.mkdir()
            slot = {"function": "shared"}
            bindings = {
                "gpu_object": {"hal_slots": {"0x10": slot, "0x18": slot}},
                "classes": [{"class_label": "OBJTEST", "hal_slots": {"0x20": slot}}],
            }
            (reports / "gv100-engine-hal-bindings.json").write_text(json.dumps(bindings))
            loader = Mock(return_value=({"shared": (0, 1)}, b"\x00", []))
            with (
                patch.dict(sys.modules, {"unicorn": unicorn, "unicorn.x86_const": registers}),
                patch.dict(main.__globals__, ROOT=root, load_text_and_relocations=loader,
                           _discover_rm_object=lambda _: root / "not-read.o"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(main([]), 0)
            report = json.loads((reports / "gv100-hal-stub-bodies.json").read_text())

        loader.assert_called_once()
        self.assertEqual(cpu.emu_start.call_count, 2)  # Two scratch fills for one function.
        self.assertEqual(report["functions"], {"shared": {"bytes": 1, "kind": "constant", "eax": "0x2a"}})
        self.assertEqual(report["classes"], {
            "OBJGPU": {"slots": 2, "constant_or_empty_slots": 2},
            "OBJTEST": {"slots": 1, "constant_or_empty_slots": 1},
        })
        self.assertEqual(report["totals"], {"bound_functions": 1, "classified": 1, "constant_or_empty": 1})
