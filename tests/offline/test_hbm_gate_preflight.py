#!/usr/bin/env python3
"""Test HBM gate preflight and restoration without touching a live GPU."""

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import hbm_gate


class HbmPrewriteTests(unittest.TestCase):
    def run_gate(self, samples, *, write_error=None, extra_args=(), report_path=None):
        with tempfile.TemporaryDirectory() as td:
            param = Path(td) / "ndiv"
            param.write_text("65\n")
            events = []

            def telemetry(_gpu):
                events.append("telemetry")
                return next(samples)

            def write(path, ndiv):
                self.assertEqual(path, param)
                events.append(ndiv)
                path.write_text(f"{ndiv}\n")
                if write_error and ndiv == 67:
                    raise write_error

            with (mock.patch.dict(hbm_gate.SYSFS_PARAM_BY_ARCH, {"ga100": param}),
                  mock.patch.object(hbm_gate, "resolve_live_nvidia_smi_id", return_value="0"),
                  mock.patch.object(hbm_gate, "sysfs_param_lock", side_effect=lambda *a, **kw: contextlib.nullcontext()),
                  mock.patch.object(hbm_gate, "query_ecc_and_temp_nvidia_smi", side_effect=telemetry),
                  mock.patch.object(hbm_gate, "write_sysfs_ndiv", side_effect=write),
                  mock.patch.object(hbm_gate, "run_cuda_sweep_subprocess", side_effect=AssertionError("unexpected sweep")),
                  mock.patch.object(hbm_gate.time, "sleep"),
                  contextlib.redirect_stdout(io.StringIO()) as stdout,
                  contextlib.redirect_stderr(io.StringIO()) as stderr):
                args = ["--arch", "ga100", "--ndiv", "67", *extra_args]
                if report_path is not None:
                    args.extend(["--json-out", str(report_path)])
                rc = hbm_gate.main(args)
            self.assertEqual(param.read_text(), "65\n")
            return rc, events, stdout.getvalue(), stderr.getvalue()

    def test_unsafe_prewrite_sample_never_writes_or_restores(self):
        baseline = hbm_gate.EccSample(sec_total=0, ded_total=0, gpu_temp_c=50, mem_clock_mhz=1755)
        for sample, verdict in (
            (hbm_gate.EccSample(sec_total=0, ded_total=0, gpu_temp_c=90, mem_clock_mhz=1755),
             "FAIL_THERMAL"),
            (hbm_gate.EccSample(sec_total=0, ded_total=0, gpu_temp_c=50, mem_temp_c=90, mem_clock_mhz=1755),
             "FAIL_THERMAL"),
            (hbm_gate.EccSample(available=False), "FAIL_TELEMETRY_UNAVAILABLE"),
        ):
            with self.subTest(sample=sample):
                rc, events, stdout, _ = self.run_gate(iter([baseline, sample, sample, baseline]))
                self.assertEqual(rc, 1)
                self.assertEqual(events, ["telemetry", "telemetry"])
                report = json.loads(stdout)
                self.assertEqual(report["history"][0]["verdict"], verdict)
                self.assertIsNone(report["restore_ok"])

    def test_read_only_probe_does_not_report_restoration(self):
        hot = hbm_gate.EccSample(sec_total=0, ded_total=0, gpu_temp_c=90, mem_clock_mhz=1755)
        rc, events, stdout, _ = self.run_gate(iter([hot]), extra_args=("--no-sysfs",))
        self.assertEqual(rc, 1)
        self.assertEqual(events, ["telemetry"])
        self.assertIsNone(json.loads(stdout)["restore_ok"])

    def test_baseline_clock_is_required_before_trying_a_rung(self):
        baseline = hbm_gate.EccSample(sec_total=0, ded_total=0, gpu_temp_c=50)
        with tempfile.TemporaryDirectory() as td:
            report_path = Path(td) / "report.json"
            report_path.write_text(json.dumps({"recommended_ndiv": 82, "restore_ok": True}))
            rc, events, stdout, stderr = self.run_gate(iter([baseline]), report_path=report_path)
            self.assertEqual(rc, 2)
            self.assertEqual(events, ["telemetry"])
            self.assertIn("cannot verify NDIV restoration", stderr)
            report = json.loads(report_path.read_text())
            self.assertIsNone(report["recommended_ndiv"])
            self.assertIsNone(report["restore_ok"])
            self.assertEqual(report["history"], [])
            self.assertIn("initial memory clock unavailable", report["probe_error"])
            self.assertEqual(report, json.loads(stdout))

    def test_ladder_stops_and_restores_when_telemetry_is_lost(self):
        baseline = hbm_gate.EccSample(sec_total=0, ded_total=0, gpu_temp_c=50, mem_clock_mhz=1755)
        unavailable = hbm_gate.EccSample(available=False)
        samples = iter([baseline, baseline, baseline, unavailable, *([baseline] * 5)])
        rc, events, stdout, _ = self.run_gate(samples, extra_args=("--ladder", "70,68,66"))
        self.assertEqual(rc, 1)
        self.assertEqual(events, ["telemetry", "telemetry", 70, "telemetry", "telemetry", 65, "telemetry"])
        report = json.loads(stdout)
        self.assertEqual([rung["verdict"] for rung in report["history"]],
                         ["FAIL_CLOCK_UNAPPLIED", "FAIL_TELEMETRY_UNAVAILABLE"])
        self.assertIs(report["restore_ok"], True)

    def test_failed_write_is_still_followed_by_restore(self):
        baseline = hbm_gate.EccSample(sec_total=0, ded_total=0, gpu_temp_c=50, mem_clock_mhz=1755)
        rc, events, stdout, stderr = self.run_gate(iter([baseline] * 3), write_error=OSError("write failed"))
        self.assertEqual(rc, 1)
        self.assertEqual(events, ["telemetry", "telemetry", 67, 65, "telemetry"])
        self.assertIs(json.loads(stdout)["restore_ok"], True)
        self.assertIn("write failed", stderr)

    def test_ecc_deltas_are_null_only_when_telemetry_is_unavailable(self):
        def gate(before, after):
            return hbm_gate.evaluate_gate(
                arch="ga100",
                ndiv=70,
                sweeps=2,
                max_temp_c=85,
                ecc_before=before,
                ecc_after=after,
                byte_mismatches=0,
                fp16_digests=["a", "a"],
                fp32_digests=["b", "b"],
                clock_verified=True,
            )

        def sample(sec, ded):
            return hbm_gate.EccSample(sec_total=sec, ded_total=ded, gpu_temp_c=55, mem_temp_c=65, mem_clock_mhz=1890.0)

        zero = gate(sample(4, 2), sample(4, 2))
        self.assertEqual((zero.verdict, zero.sec_delta, zero.ded_delta), ("PASS", 0, 0))

        positive = gate(sample(4, 2), sample(6, 3))
        self.assertEqual((positive.verdict, positive.sec_delta, positive.ded_delta), ("FAIL_ECC_DELTA", 2, 1))

        reset = gate(sample(5, 0), sample(0, 0))
        self.assertEqual(reset.verdict, "FAIL_TELEMETRY_UNAVAILABLE")
        self.assertIsNone(reset.sec_delta)
        self.assertIsNone(reset.ded_delta)

        missing = gate(hbm_gate.EccSample(available=False, error="nvidia-smi not found"), sample(0, 0))
        self.assertEqual(missing.verdict, "FAIL_TELEMETRY_UNAVAILABLE")
        self.assertIsNone(missing.sec_delta)
        self.assertIsNone(missing.ded_delta)


if __name__ == "__main__":
    unittest.main()
