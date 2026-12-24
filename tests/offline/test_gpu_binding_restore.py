#!/usr/bin/env python3
"""Offline checks for restoring one GPU without unloading a peer."""

import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import gpu_binding


class RestoreTargetTests(unittest.TestCase):
    target = "0000:01:00.0"
    peer = "0000:02:00.0"
    extra = "0000:04:00.0"

    def run_restore(self, target_driver, peer_driver, peer_class="0x030200", module_loaded=True,
                    dma_pinned=False, pin_survives_unbind=False, bdfs=None, extra=None, fail=(),
                    rmmod_timeout=False):
        """dma_pinned: rmmod fails while a GPU is still bound to nvidia_rs, as when the driver
        has enabled DMA ("DMA ownership pins nvidia_rs; unbind this GPU before unloading").
        pin_survives_unbind: rmmod fails even after the unbind (retained DMA keeps the pin).
        bdfs: the GPUs named on the command line (default: only the target).
        fail: (driver, "bind" or "unbind", GPU) writes that raise OSError.
        rmmod_timeout: rmmod does not return in time and the module stays loaded."""
        bdfs = bdfs or [self.target]
        self.unbinds = 0
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            devices = root / "devices"
            stock = root / "drivers/nvidia"
            replacement = root / "drivers/nvidia_rs"
            module = root / "module/nvidia_rs"
            for path in (devices, stock, replacement):
                path.mkdir(parents=True)
            if module_loaded:
                module.mkdir(parents=True)
            drivers = {"nvidia": stock, "nvidia_rs": replacement, "vfio-pci": root / "drivers/vfio-pci"}

            def add_gpu(bdf, name, device_class="0x030200"):
                driver = drivers.get(name)
                device = devices / bdf
                device.mkdir()
                (device / "vendor").write_text("0x10de\n")
                (device / "class").write_text(device_class + "\n")
                if driver is not None:
                    driver.mkdir(parents=True, exist_ok=True)
                    (device / "driver").symlink_to(driver)
                    (driver / bdf).symlink_to(device)

            if target_driver != "missing":
                add_gpu(self.target, target_driver)
            if peer_driver is not None:
                add_gpu(self.peer, peer_driver, peer_class)

            if extra is not None:
                add_gpu(self.extra, extra)

            def bind(path, bdf):
                self.assertIn(bdf, bdfs)
                if (path.parent.name, path.name, bdf) in fail:
                    raise OSError(19, "No such device")
                if path == replacement / "unbind":
                    self.unbinds += 1
                    (devices / bdf / "driver").unlink()
                    (replacement / bdf).unlink()
                    return
                self.assertEqual(path, stock / "bind")
                (devices / bdf / "driver").symlink_to(stock)

            def unload(cmd, **_kwargs):
                self.assertEqual(cmd, ["rmmod", "nvidia_rs"])
                if rmmod_timeout:
                    raise subprocess.TimeoutExpired(cmd, 120)
                if pin_survives_unbind or (dma_pinned and any(replacement.iterdir())):
                    return subprocess.CompletedProcess(
                        cmd, 1, "", "rmmod: ERROR: Module nvidia_rs is in use")
                for entry in replacement.iterdir():
                    (devices / entry.name / "driver").unlink()
                    entry.unlink()
                module.rmdir()  # a successful rmmod removes /sys/module/nvidia_rs
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (mock.patch.multiple(gpu_binding, DEVICES=devices, ORIGINAL=stock,
                                      REPLACEMENT=module),
                  mock.patch.object(gpu_binding.os, "geteuid", return_value=0),
                  mock.patch.object(gpu_binding, "blocked_nvidia_task", return_value=None),
                  mock.patch.object(gpu_binding, "smi_row", return_value={"memory_used_mib": 0}),
                  mock.patch.object(gpu_binding.subprocess, "run", side_effect=unload) as rmmod,
                  mock.patch.object(gpu_binding, "write", side_effect=bind) as write,
                  contextlib.redirect_stdout(io.StringIO()) as out):
                code = gpu_binding.main(["restore", *bdfs])
            binds = sum(1 for call in write.call_args_list if call.args[0] == stock / "bind")
            return code, json.loads(out.getvalue()), rmmod.call_count, binds

    def test_restoring_stock_or_unbound_target_keeps_other_gpu_bound(self):
        for driver, writes in (("nvidia", 0), (None, 1)):
            with self.subTest(driver=driver):
                result, report, unloads, binds = self.run_restore(driver, "nvidia_rs")
                self.assertEqual(result, 0)
                self.assertEqual(unloads, 0)
                self.assertEqual(binds, writes)
                self.assertEqual(report["bindings_final"][self.peer], "nvidia_rs")

    def test_refuses_global_unload_when_the_target_and_peer_both_use_nvdriver(self):
        result, report, unloads, binds = self.run_restore("nvidia_rs", "nvidia_rs")
        self.assertEqual(result, 1)
        self.assertIn(self.peer, report["error"])
        self.assertEqual((unloads, binds), (0, 0))

    def test_driver_bindings_include_peers_outside_display_inventory(self):
        result, report, unloads, binds = self.run_restore("nvidia_rs", "nvidia_rs", "0x120000")
        self.assertEqual(result, 1)
        self.assertNotIn(self.peer, report["bindings_final"])
        self.assertIn(self.peer, report["error"])
        self.assertEqual((unloads, binds), (0, 0))

    def test_rejects_missing_or_foreign_target_before_unloading(self):
        for driver in ("missing", "vfio-pci"):
            with self.subTest(driver=driver):
                result, _, unloads, binds = self.run_restore(driver, "nvidia_rs")
                self.assertEqual(result, 1)
                self.assertEqual((unloads, binds), (0, 0))

    def test_unbound_target_can_restore_without_nvdriver_loaded(self):
        result, report, unloads, binds = self.run_restore(None, "nvidia", module_loaded=False)
        self.assertEqual(result, 0)
        self.assertEqual((unloads, binds), (0, 1))
        self.assertEqual(report["bindings_final"][self.target], "nvidia")

    def test_restoring_the_only_nvdriver_gpu_still_unloads_and_rebinds(self):
        result, report, unloads, binds = self.run_restore("nvidia_rs", "nvidia")
        self.assertEqual(result, 0)
        self.assertEqual((unloads, binds), (1, 1))
        self.assertEqual(report["bindings_final"][self.target], "nvidia")

    def test_unbinds_a_dma_pinned_target_before_unloading(self):
        # [O] RTX 5060 (GB206) after CUDA work: `rmmod nvidia_rs` alone failed with "in use";
        # unbinding the GPU from nvidia_rs first let rmmod and the stock rebind succeed.
        result, report, unloads, binds = self.run_restore("nvidia_rs", None, dma_pinned=True)
        self.assertEqual(result, 0)
        self.assertEqual((self.unbinds, unloads, binds), (1, 1, 1))
        self.assertEqual(report["bindings_final"][self.target], "nvidia")

    def test_failed_unload_after_unbind_reports_the_gpu_as_unbound(self):
        # The unbind worked but the module is still pinned: the GPU is no longer with nvidia_rs.
        result, report, unloads, binds = self.run_restore("nvidia_rs", None, pin_survives_unbind=True)
        self.assertEqual(result, 1)
        self.assertEqual((self.unbinds, unloads, binds), (1, 1, 0))
        self.assertIsNone(report["bindings_final"][self.target])
        self.assertNotIn("stays with it", report["error"])
        self.assertIn("unbound", report["error"])

    def test_group_restore_unbinds_all_unloads_once_and_rebinds_each(self):
        # [O] two Tesla M10 dies under one nvidia_rs after CUDA work: restoring either alone is
        # refused because the other is still bound, so neither could be handed back.
        both = [self.target, self.peer]
        for order in (both, both[::-1]):
            with self.subTest(order=order):
                result, report, unloads, binds = self.run_restore(
                    "nvidia_rs", "nvidia_rs", dma_pinned=True, bdfs=order)
                self.assertEqual(result, 0, report["error"])
                self.assertEqual((self.unbinds, unloads, binds), (2, 1, 2))
                self.assertEqual(report["bindings_final"], {bdf: "nvidia" for bdf in both})

    def test_group_restore_accepts_gpus_already_released_or_restored(self):
        both = [self.target, self.peer]
        for peer_driver, unbinds, binds_expected in (("unbound", 1, 2), ("nvidia", 1, 1)):
            with self.subTest(peer_driver=peer_driver):
                result, report, unloads, binds = self.run_restore("nvidia_rs", peer_driver, bdfs=both)
                self.assertEqual(result, 0, report["error"])
                self.assertEqual((self.unbinds, unloads, binds), (unbinds, 1, binds_expected))

    def test_group_restore_refuses_an_absent_gpu_before_changes(self):
        third = "0000:03:00.0"
        result, report, unloads, binds = self.run_restore(
            "nvidia_rs", "nvidia_rs", bdfs=[self.target, third])
        self.assertEqual(result, 1)
        self.assertEqual((self.unbinds, unloads, binds), (0, 0, 0))

    def test_group_restore_refuses_a_peer_that_was_not_named(self):
        result, report, unloads, binds = self.run_restore(
            "nvidia_rs", "nvidia_rs", extra="nvidia_rs", bdfs=[self.target, self.peer])
        self.assertEqual(result, 1)
        self.assertIn(self.extra, report["error"])
        self.assertEqual((self.unbinds, unloads, binds), (0, 0, 0))

    def test_group_restore_continues_and_reports_after_a_failed_bind(self):
        both = [self.target, self.peer]
        for bad, good in (both, both[::-1]):
            with self.subTest(bad=bad):
                result, report, unloads, _ = self.run_restore(
                    "nvidia_rs", "nvidia_rs", bdfs=both, fail={("nvidia", "bind", bad)})
                self.assertEqual((result, unloads), (1, 1))
                self.assertIn(bad, report["error"])
                self.assertIn("No such device", report["restored_each"][bad]["error"])
                self.assertEqual(report["bindings_final"], {bad: None, good: "nvidia"})

    def test_group_restore_binds_nothing_while_a_member_stays_on_nvidia_rs(self):
        both = [self.target, self.peer]
        result, report, unloads, binds = self.run_restore(
            "nvidia_rs", "nvidia_rs", bdfs=both, fail={("nvidia_rs", "unbind", self.peer)})
        self.assertEqual((result, unloads, binds), (1, 0, 0))
        self.assertEqual(report["group_unbound"], [self.target])
        self.assertIn("still loaded", report["error"])
        self.assertEqual(report["bindings_final"], {self.target: None, self.peer: "nvidia_rs"})

    def test_group_restore_tries_a_failed_unload_once_and_binds_nothing(self):
        both = [self.target, self.peer]
        result, report, unloads, binds = self.run_restore(
            "nvidia_rs", "nvidia_rs", bdfs=both, pin_survives_unbind=True)
        self.assertEqual((result, unloads, binds), (1, 1, 0))
        self.assertIn("still loaded", report["error"])
        self.assertEqual(report["bindings_final"], {bdf: None for bdf in both})

    def test_group_restore_reports_an_unload_timeout_and_binds_nothing(self):
        both = [self.target, self.peer]
        result, report, unloads, binds = self.run_restore(
            "nvidia_rs", "nvidia_rs", bdfs=both, rmmod_timeout=True)
        self.assertEqual((result, unloads, binds), (1, 1, 0))
        self.assertIn("timed out", report["restored_each"][self.peer]["error"])
        self.assertEqual(report["restored_each"][self.peer]["restore_steps"], ["unbound from nvidia_rs"])
        self.assertIn("still loaded", report["error"])

    def test_single_restore_reports_its_steps_after_an_unload_timeout(self):
        result, report, unloads, binds = self.run_restore("nvidia_rs", None, rmmod_timeout=True)
        self.assertEqual((result, unloads, binds), (1, 1, 0))
        self.assertIn("timed out", report["error"])
        self.assertEqual(report["restore_steps"], ["unbound from nvidia_rs"])

    def test_single_restore_reports_its_steps_after_a_failed_bind(self):
        result, report, unloads, binds = self.run_restore(
            "nvidia_rs", None, fail={("nvidia", "bind", self.target)})
        self.assertEqual((result, unloads), (1, 1))
        self.assertIn("No such device", report["error"])
        self.assertEqual(report["restore_steps"][0], "unbound from nvidia_rs")
        self.assertEqual(report["bindings_final"][self.target], None)

    def test_only_restore_takes_several_gpus(self):
        with (mock.patch.object(gpu_binding.os, "geteuid", return_value=0),
              contextlib.redirect_stderr(io.StringIO())):
            for argv in (["release", self.target, self.peer], ["restore", self.target, self.target]):
                with self.subTest(argv=argv), self.assertRaises(SystemExit):
                    gpu_binding.main(argv)


if __name__ == "__main__":
    unittest.main()
