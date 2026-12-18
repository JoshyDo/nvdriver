#!/usr/bin/env python3
"""Offline unit tests for tools/vm/gtt_evict_probe.c and tools/vm/run_gtt_evict_v100.py."""
from __future__ import annotations

import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = ROOT / "tools/vm/run_gtt_evict_v100.py"
PROBE_SRC = ROOT / "tools/vm/gtt_evict_probe.c"


def load_runner():
    spec = importlib.util.spec_from_file_location("run_gtt_evict_v100", RUNNER_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HASH_OK = "20b7067ab39f504cbff323441ebc4cf6aa6cf8399d38d2a87ee8750a9de1d0c3"
HASH_BAD = "0000000000000000000000000000000000000000000000000000000000000000"

SAMPLE_CONTROL_LOG = f"""\
[    1.973875] GTT_EVICT_PROBE_START mode=control kernel=7.0.0-48-generic page_size=4096 taint=12288 grant_mib=32 max_fillers=128
[    6.247474] GTT_EVICT_PROBE_GPU bdf=0000:01:00.0 vendor=0x10de device=0x1db1 gpu_id=0x100 fb_size=0x400000000
[    6.258536] GTT_EVICT_PROBE_STEP1_A handle=0x40000001 offset=0x0 size=0x2000000 attr=0x11800000 attr2=0x100005 flags=0x8000
[   10.524510] GTT_EVICT_PROBE_STEP2_DONE sha256_before={HASH_OK} pre_unmap_match=1
[   10.753759] GTT_EVICT_PROBE_STEP3_B handle=0x40000031 fillers=47 offset=0x0 size=0x2000000 attr=0x9800000 phys=1 reused_a_extent=0
[   10.761901] GTT_EVICT_PROBE_STEP4_OK mode=control A=0x40000001 A_orig_off=0x0 B=0x40000031 B_off=0x0 B_phys=1 fillers=47 last_filler_off=0x5e000000
[   10.767004] GTT_EVICT_PROBE_STEP5_FREED_B handle=0x40000031
[   10.802610] GTT_EVICT_PROBE_STEP5_GPU_MAP_A handle=0x40000001 h_va=0x70000001 va=0x120000000 st=0x0
[   14.750098] GTT_EVICT_PROBE_STEP6_HASH sha256_before={HASH_OK} sha256_after={HASH_OK} match=1 diff_words=0 first_diff=-1 exp=0x0 got=0x0
[   14.761784] GTT_EVICT_PROBE_DONE mode=control rc=0 taint_end=12288
[   15.015526] NV_RS_VFIO_RUN_END rc=0
[   15.230882] NV_RS_VFIO_RMMOD_OK
"""

SAMPLE_TEST_LOG = f"""\
[    1.932637] GTT_EVICT_PROBE_START mode=test kernel=7.0.0-48-generic page_size=4096 taint=12288 grant_mib=32 max_fillers=128
[    6.213877] GTT_EVICT_PROBE_GPU bdf=0000:01:00.0 vendor=0x10de device=0x1db1 gpu_id=0x100 fb_size=0x400000000
[    6.231577] GTT_EVICT_PROBE_STEP1_A handle=0x40000001 offset=0x0 size=0x2000000 attr=0x11800000 attr2=0x100005 flags=0x8000
[   10.472100] GTT_EVICT_PROBE_STEP2_DONE sha256_before={HASH_OK} pre_unmap_match=1
[   10.723198] NV618_TRACE: stage=1(evict_one_begin) client=0xc1d00000 handle=0x40000001 vram=0x0 bytes=0x2000000 tok=0x1 code=0x0 gtt_pages=8192
[   10.751791] GTT_EVICT_PROBE_STEP3_B handle=0x40000031 fillers=47 offset=0x0 size=0x2000000 attr=0x11800000 phys=2 reused_a_extent=1
[   10.757992] GTT_EVICT_PROBE_STEP4_OK mode=test A=0x40000001 A_orig_off=0x0 B=0x40000031 B_off=0x0 B_phys=2 fillers=47 last_filler_off=0x5e000000
[   10.762344] GTT_EVICT_PROBE_STEP5_FREED_B handle=0x40000031
[   10.811762] GTT_EVICT_PROBE_STEP5_GPU_MAP_A handle=0x40000001 h_va=0x70000001 va=0x120000000 st=0x0
[   14.761688] GTT_EVICT_PROBE_STEP6_HASH sha256_before={HASH_OK} sha256_after={HASH_OK} match=1 diff_words=0 first_diff=-1 exp=0x0 got=0x0
[   14.773576] GTT_EVICT_PROBE_DONE mode=test rc=0 taint_end=12288
[   14.977727] NV_RS_VFIO_RUN_END rc=0
[   15.148285] NV_RS_VFIO_RMMOD_OK
"""


class GttEvictProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runner = load_runner()

    def test_compile_and_self_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_path = self.runner.compile_probe(Path(tmp), src=PROBE_SRC)
            res = subprocess.run(
                [str(bin_path), "--mode", "invalid"],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            self.assertEqual(res.returncode, 2)

    def test_build_modparams_and_guest_cmd(self):
        self.assertEqual(
            self.runner.build_modparams(gtt_evict=0),
            "gtt=1 gtt_evict=0 NVreg_GTTsize=64 vram_limit_mb=2048",
        )
        self.assertEqual(
            self.runner.build_modparams(gtt_evict=1, gtt_size_mb=128, vram_limit_mb=1024),
            "gtt=1 gtt_evict=1 NVreg_GTTsize=128 vram_limit_mb=1024",
        )
        with self.assertRaises(ValueError):
            self.runner.build_modparams(gtt_evict=2)
        cmd = self.runner.build_guest_cmd("/var/tmp/bin/gtt_evict_probe", mode="test")
        self.assertIn("--mode test", cmd)
        self.assertIn("GTT_EVICT_PROBE_", cmd)

    def test_host_preflight_blocks_oops_and_d_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            taint = Path(tmp) / "tainted"
            taint.write_text("12288\n", encoding="utf-8")
            self.runner.check_host_preflight(taint_path=taint, ps_output="S systemd\nI nvidia_rs_rt0\n")

            taint.write_text("12416\n", encoding="utf-8")  # 12288 | 128
            with self.assertRaises(RuntimeError):
                self.runner.check_host_preflight(taint_path=taint, ps_output="S systemd\n")

            taint.write_text("12288\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                self.runner.check_host_preflight(taint_path=taint, ps_output="D nv_open_q\n")

    def test_evaluate_runs_passes_on_valid_control_and_test(self):
        res = self.runner.evaluate_runs(SAMPLE_CONTROL_LOG, SAMPLE_TEST_LOG)
        self.assertTrue(res["passed"], res)
        self.assertTrue(res["control"]["passed"])
        self.assertTrue(res["test"]["passed"])
        self.assertTrue(res["test"]["has_kernel_trace"])

    def test_evaluate_runs_rejects_test_spill_or_hash_mismatch(self):
        spilled_test = SAMPLE_TEST_LOG.replace(
            "attr=0x11800000 phys=2 reused_a_extent=1",
            "attr=0x9800000 phys=1 reused_a_extent=0",
        )
        res = self.runner.evaluate_runs(SAMPLE_CONTROL_LOG, spilled_test)
        self.assertFalse(res["passed"])
        self.assertFalse(res["test"]["passed"])

        bad_hash = SAMPLE_TEST_LOG.replace(
            f"sha256_after={HASH_OK} match=1 diff_words=0",
            f"sha256_after={HASH_BAD} match=0 diff_words=4",
        )
        res2 = self.runner.evaluate_runs(SAMPLE_CONTROL_LOG, bad_hash)
        self.assertFalse(res2["passed"])
        self.assertFalse(res2["test"]["passed"])

    def test_evaluate_runs_rejects_guest_xid_or_oops_taint(self):
        with_xid = SAMPLE_TEST_LOG + "[   14.800000] NVRM: Xid (PCI:0000:01:00): 31, pid=42\n"
        res = self.runner.evaluate_runs(SAMPLE_CONTROL_LOG, with_xid)
        self.assertFalse(res["passed"])

        with_oops = SAMPLE_TEST_LOG.replace("taint_end=12288", "taint_end=12416")
        res2 = self.runner.evaluate_runs(SAMPLE_CONTROL_LOG, with_oops)
        self.assertFalse(res2["passed"])

        bad_taint = SAMPLE_TEST_LOG.replace("taint_end=12288", "taint_end=nan")
        res3 = self.runner.evaluate_runs(SAMPLE_CONTROL_LOG, bad_taint)
        self.assertFalse(res3["passed"])

        wrong_extent = SAMPLE_TEST_LOG.replace(
            "handle=0x40000031 fillers=47 offset=0x0",
            "handle=0x40000031 fillers=47 offset=0x2000000",
        )
        res4 = self.runner.evaluate_runs(SAMPLE_CONTROL_LOG, wrong_extent)
        self.assertFalse(res4["passed"])


if __name__ == "__main__":
    unittest.main()
