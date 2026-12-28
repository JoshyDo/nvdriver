import contextlib
import io
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, mock_open, patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools/gpu_load.py"


class GpuLoadTests(unittest.TestCase):
    def test_expired_deadline_without_completed_launch_is_failure(self):
        self.check_load([0.0, 1.0], 0, "no CUDA launches completed")

    def test_sync_failure_does_not_report_completion(self):
        self.check_load([0.0, 0.1], 1, "sync failed: CUresult 1", sync_status=1)

    def test_completed_launch_reports_success(self):
        self.check_load([0.0, 0.1, 1.0], 1, None)

    def check_load(self, times, launches, error, sync_status=0):
        cu = Mock()
        for name in (
            "cuInit", "cuDeviceGet", "cuDeviceGetPCIBusId", "cuCtxCreate_v2",
            "cuModuleLoadData", "cuModuleGetFunction", "cuMemAlloc_v2", "cuLaunchKernel",
        ):
            getattr(cu, name).return_value = 0
        cu.cuCtxSynchronize.return_value = sync_status
        stdout = io.StringIO()
        with (
            patch.object(sys, "argv", [str(SCRIPT), "1"]),
            patch.dict("os.environ", {"GPU_LOAD_PROC": "/proc"}),
            patch("builtins.open", side_effect=[mock_open(read_data="0")(),
                                               mock_open(read_data="")()]),
            patch("glob.glob", return_value=[]),
            patch("signal.alarm"),
            patch("ctypes.CDLL", return_value=cu),
            patch("time.monotonic", side_effect=times),
            contextlib.redirect_stdout(stdout),
        ):
            if error is None:
                runpy.run_path(str(SCRIPT))
            else:
                with self.assertRaisesRegex(SystemExit, error):
                    runpy.run_path(str(SCRIPT))
        self.assertEqual(cu.cuLaunchKernel.call_count, launches)
        if error is None:
            self.assertIn("load_ready=1", stdout.getvalue())
            self.assertIn("done: 1 launches", stdout.getvalue())
        else:
            self.assertNotIn("load_ready=1", stdout.getvalue())
            self.assertNotIn("done:", stdout.getvalue())
