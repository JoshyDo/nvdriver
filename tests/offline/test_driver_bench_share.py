import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from driver_bench_share import scrub


class BenchmarkExportTests(unittest.TestCase):
    def test_allocation_fallback_keeps_structured_errors_without_details(self):
        metric = "vram_3072_mib_first_touch_us"
        allocation_error = {"code": 2, "source": "cuda", "operation": "cuMemAlloc"}
        query_error = {"code": 1, "source": "cuda", "operation": "cuMemGetInfo"}
        fallback = {
            "bytes": 3 * 1024**3,
            "error": {**allocation_error, "detail": "private allocation log"},
            "free_vram_error": {**query_error, "detail": "private query log"},
        }
        run = {
            "schema": 1,
            "driver": {"module": "nvidia_rs", "cuda_driver_api": 12090},
            "settings": {"repetitions": 1, "timeout_s": 1},
            "passed": True,
            "stop": None,
            "worker_errors": [],
            "metrics": {metric: {"trials": [{"value": 1.0, "fallbacks": [fallback]}]}},
        }
        shared = scrub(run, set(), {metric}, {"cuMemAlloc", "cuMemGetInfo"}, set())
        self.assertEqual(shared["metrics"][metric]["trials"][0]["fallbacks"], [{
            "bytes": fallback["bytes"],
            "error": allocation_error,
            "free_vram_error": query_error,
        }])
