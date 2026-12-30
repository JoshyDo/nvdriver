#!/usr/bin/env python3
"""Offline tests for portable toolchain and artifact resolution in
test_gpu_firmware_unpack.py, test_timer_timeout_vgx.py, and
timer-timeout-provenance-report.py.
"""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class FirmwareUnpackAndVgxPortabilityTest(unittest.TestCase):
    def test_firmware_unpack_resolves_recorded_home_geodd_paths_into_repo(self):
        mod = _load("test_gpu_firmware_unpack", "tools/test_gpu_firmware_unpack.py")
        with tempfile.TemporaryDirectory() as tmp:
            missing_recorded = str(
                Path(tmp) / "missing-checkout" / "analysis/acr-580/11430c8-24.packed"
            )
            resolved = mod._resolve_repo_artifact(missing_recorded)
            self.assertTrue(resolved.is_file())
            self.assertEqual(resolved, ROOT / "analysis/acr-580/11430c8-24.packed")

            with self.assertRaises(FileNotFoundError):
                mod._resolve_repo_artifact(str(Path(tmp) / "missing.bin"))

    def test_vgx_resolves_kernel_src_and_rustc_from_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in ("conftest.sh", "nvidia/os-interface.c", "common/inc/nv-linux.h"):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {
                "NV_RS_KERNEL_SRC": str(root),
                "RUSTC": "/custom/bin/rustc",
            }):
                mod = _load("test_timer_timeout_vgx", "tools/test_timer_timeout_vgx.py")
                self.assertEqual(mod.ARTIFACT, root)
                self.assertEqual(mod._find_rustc(), "/custom/bin/rustc")

    def test_provenance_report_is_importable_and_honors_analysis_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"NV_RS_ANALYSIS_ROOT": tmp}):
                mod = _load(
                    "timer_timeout_provenance_report",
                    "tools/timer-timeout-provenance-report.py",
                )
                self.assertEqual(mod.ANALYSIS_ROOT, Path(tmp))

    def test_provenance_write_replaces_report_and_keeps_mode(self):
        mod = _load(
            "timer_timeout_provenance_report",
            "tools/timer-timeout-provenance-report.py",
        )
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "report.json"
            destination.write_text("prior\n", encoding="utf-8")
            mod.write_atomic(destination, json.dumps({"ok": True}, indent=2) + "\n")
            self.assertEqual(json.loads(destination.read_text(encoding="utf-8")), {"ok": True})
            self.assertEqual(os.listdir(tmp), ["report.json"])
            umask = os.umask(0)
            os.umask(umask)
            self.assertEqual(destination.stat().st_mode & 0o777, 0o666 & ~umask)

    def test_provenance_write_preserves_prior_report_on_partial_write(self):
        mod = _load(
            "timer_timeout_provenance_report",
            "tools/timer-timeout-provenance-report.py",
        )
        real_named_temporary_file = mod.NamedTemporaryFile

        def partial_writer(*args, **kwargs):
            stream = real_named_temporary_file(*args, **kwargs)
            real_write = stream.write

            def write_half_then_fail(text):
                real_write(text[: len(text) // 2])
                stream.flush()
                raise OSError("injected partial write")

            stream.write = write_half_then_fail
            return stream

        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "report.json"
            destination.write_text("prior\n", encoding="utf-8")
            with mock.patch.object(mod, "NamedTemporaryFile", partial_writer):
                with self.assertRaises(OSError):
                    mod.write_atomic(destination, '{"new": true}\n' * 100)
            self.assertEqual(destination.read_text(encoding="utf-8"), "prior\n")
            self.assertEqual(os.listdir(tmp), ["report.json"])


if __name__ == "__main__":
    unittest.main()
