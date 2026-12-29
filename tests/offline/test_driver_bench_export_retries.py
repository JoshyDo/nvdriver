import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from driver_bench_share import scrub


class BenchmarkRetryExportTests(unittest.TestCase):
    def test_context_creation_retries_survive_export_without_raw_details(self):
        metric = "context_after_free_us"
        error = {"code": 2, "source": "cuda", "operation": "cuCtxCreate_v2"}
        sample = {"value": 20_000.0, "bytes": 1 << 30}
        run = {
            "schema": 1,
            "driver": {"module": "nvidia_rs", "cuda_driver_api": 12090},
            "settings": {"repetitions": 1, "timeout_s": 1},
            "passed": True,
            "stop": None,
            "worker_errors": [],
            "metrics": {metric: {"trials": [{
                **sample,
                "retries": [{**error, "detail": detail} for detail in ("first log", "second log")],
            }]}},
        }
        shared = scrub(run, set(), {metric}, {"cuCtxCreate_v2"}, set())
        self.assertEqual(shared["metrics"][metric]["trials"], [
            {**sample, "retries": [error, error]},
        ])
