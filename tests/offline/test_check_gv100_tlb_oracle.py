import importlib.util
from pathlib import Path
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[2] / "tools/check_gv100_tlb_oracle.py"
SPEC = importlib.util.spec_from_file_location("check_gv100_tlb_oracle", SCRIPT)
oracle = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(oracle)


class UvmSourceResolutionTest(unittest.TestCase):
    def test_explicit_kernel_source_precedes_analysis_root_with_fallback(self):
        kernel = Path("/synthetic/kernel/nvidia-uvm")
        analysis = Path("/synthetic/analysis/extracted/kernel/nvidia-uvm")
        env = {"NV_RS_KERNEL_SRC": "/synthetic/kernel", "NV_RS_ANALYSIS_ROOT": "/synthetic/analysis"}
        for available, expected in (({kernel, analysis}, kernel), ({analysis}, analysis)):
            with self.subTest(available=available), mock.patch.dict(oracle.os.environ, env, clear=True):
                with mock.patch.object(Path, "is_file", autospec=True,
                                       side_effect=lambda path: path.parent in available):
                    self.assertEqual(oracle.resolve_uvm_source_dir(), expected)

    def test_missing_source_reports_both_overrides(self):
        with mock.patch.dict(oracle.os.environ, {}, clear=True), mock.patch.object(Path, "is_file", return_value=False):
            with self.assertRaisesRegex(SystemExit, "Unable to locate uvm_pascal_host.c; set NV_RS_KERNEL_SRC or NV_RS_ANALYSIS_ROOT"):
                oracle.resolve_uvm_source_dir()
