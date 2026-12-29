#!/usr/bin/env python3
"""Exercise the production Rust-object rule with real Kbuild command tracking."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KBUILD = ROOT / "kernel-open/Kbuild"
KERNEL = Path(os.environ.get("KERNEL_OUTPUT", os.environ.get(
    "KDIR", f"/lib/modules/{os.uname().release}/build")))


class RustKbuildTests(unittest.TestCase):
    def setUp(self):
        if os.uname().machine != "x86_64" or not (KERNEL / "scripts/Kbuild.include").is_file():
            self.skipTest("x86-64 kernel headers required")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "nvidia").mkdir()
        (self.root / "out/nvidia").mkdir(parents=True)
        (self.root / "compat_probes.mk").touch()
        self.source = self.root / "nvidia/nv-rust.o_binary"
        self.output = self.root / "out/nvidia/rust-core.o"
        self.saved = self.output.with_name(".rust-core.o.cmd")
        self.log = self.root / "calls"
        self.tool = self.root / "objtool"
        self.tool.write_text(
            f"#!{sys.executable}\nimport os, pathlib, sys\n"
            "assert pathlib.Path(sys.argv[-1]).read_bytes().startswith(b'\\x7fELF')\n"
            "with open(os.environ['NV_RETHUNK_LOG'], 'a') as out: out.write('call\\n')\n"
            "sys.exit(int(os.environ.get('NV_RETHUNK_FAIL', '0')))\n")
        self.tool.chmod(0o755)
        self.dep = self.root / "objtool-dependency"
        self.dep.touch()
        self.failbin = self.root / "failbin"
        self.failbin.mkdir()
        for name in ("cp", "objcopy"):
            wrapper = self.failbin / name
            wrapper.write_text(
                f"#!{sys.executable}\nimport shutil, sys\n"
                "shutil.copyfile(sys.argv[-2], sys.argv[-1])\nsys.exit(9)\n")
            wrapper.chmod(0o755)
        subprocess.run(["as", "--64", "-o", self.source], input=(
            ".text\n.globl probe\n.type probe,@function\n"
            "probe: jmp __x86_return_thunk\n.size probe,.-probe\n"
            ".section .debug_info,\"\",@progbits\n.byte 0\n"), text=True, check=True)
        self.original = self.source.read_bytes()
        self.makefile = self.root / "Makefile"
        self.makefile.write_text(f"""
src := {self.root}
obj := {self.root}/out
srctree := {KERNEL.resolve()}
objtree := $(srctree)
CONFIG_SHELL := /bin/sh
CONFIG_DEBUG_INFO_BTF := $(BTF)
OBJCOPY := objcopy
include $(srctree)/scripts/Kbuild.include
include {KBUILD}
objtool := $(src)/objtool
ifeq ($(abi),legacy)
objtool_dep = $(src)/objtool-dependency
cmd_objtool = $(if $(enabled),$(objtool) $(tag) $@)
else ifeq ($(abi),modern)
cmd_objtool = $(if $(enabled),; $(objtool) $(tag) $@)
endif
.DELETE_ON_ERROR:
.PHONY: FORCE
PHONY += FORCE
FORCE:
-include $(obj)/nvidia/.rust-core.o.cmd
""")

    def build(self, *args, fail=False, copy_fail=False):
        env = dict(os.environ, NV_RETHUNK_LOG=str(self.log),
                   NV_RETHUNK_FAIL="7" if fail else "0")
        if copy_fail:
            env["PATH"] = str(self.failbin) + os.pathsep + env["PATH"]
        result = subprocess.run(
            ["make", "-rR", "--no-print-directory", "-f", self.makefile, self.output, *args],
            capture_output=True, text=True,
            env=env)
        if not (fail or copy_fail):
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.source.read_bytes(), self.original)
        return result

    def test_command_styles_btf_and_skipped_objtool(self):
        for abi, enabled in (("legacy", "y"), ("modern", "y"), ("undefined", "y"), ("modern", "")):
            for btf in ("", "y"):
                with self.subTest(abi=abi, enabled=enabled, btf=btf):
                    for path in (self.output, self.saved, self.log):
                        path.unlink(missing_ok=True)
                    self.build(f"abi={abi}", f"enabled={enabled}", f"BTF={btf}")
                    self.assertEqual(self.log.exists(), abi != "undefined" and bool(enabled))
                    sections = subprocess.check_output(["readelf", "-SW", self.output], text=True)
                    self.assertEqual(".debug_info" in sections, not btf)

    def test_objtool_failure_stops_build_and_retries(self):
        for attempt in range(2):
            result = self.build("abi=modern", "enabled=y", fail=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.output.exists())
            self.assertFalse(self.saved.exists())
            self.assertEqual(len(self.log.read_text().splitlines()), attempt + 1)

    def test_copy_or_strip_failure_stops_before_objtool(self):
        for btf in ("", "y"):
            with self.subTest(btf=btf):
                result = self.build("abi=modern", "enabled=y", f"BTF={btf}", copy_fail=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.log.exists())
                self.assertFalse(self.output.exists())
                self.assertFalse(self.saved.exists())

    def test_interrupted_rebuild_invalidates_old_command_metadata(self):
        args = ("abi=modern", "enabled=y")
        self.build(*args)
        self.assertTrue(self.saved.exists())
        stamp = self.output.stat().st_mtime - 4
        os.utime(self.output, (stamp, stamp))
        os.utime(self.source, (stamp + 1, stamp + 1))
        result = self.build(*args, fail=True)
        self.assertNotEqual(result.returncode, 0)
        # Model the copied ELF surviving a crash before Kbuild cleanup.
        self.output.write_bytes(self.source.read_bytes())
        self.build(*args)
        self.assertEqual(len(self.log.read_text().splitlines()), 3)
        self.assertTrue(self.saved.exists())
        self.build(*args)
        self.assertEqual(len(self.log.read_text().splitlines()), 3)

    def test_command_tracking_and_objtool_dependency(self):
        for abi in ("legacy", "modern"):
            with self.subTest(abi=abi):
                for path in (self.output, self.saved, self.log):
                    path.unlink(missing_ok=True)
                args = (f"abi={abi}", "enabled=y")
                self.build(*args)
                self.build(*args)
                self.assertEqual(len(self.log.read_text().splitlines()), 1)
                self.build(*args, "tag=changed")
                self.assertEqual(len(self.log.read_text().splitlines()), 2)
                stamp = self.output.stat().st_mtime - 4
                for path, delta in ((self.source, 0), (self.output, 1), (self.tool, 2)):
                    os.utime(path, (stamp + delta, stamp + delta))
                self.build(*args, "tag=changed")
                self.assertEqual(len(self.log.read_text().splitlines()), 3)
                if abi == "legacy":
                    stamp = self.output.stat().st_mtime - 4
                    for path, delta in ((self.source, 0), (self.tool, 0),
                                        (self.output, 1), (self.dep, 2)):
                        os.utime(path, (stamp + delta, stamp + delta))
                    self.build(*args, "tag=changed")
                    self.assertEqual(len(self.log.read_text().splitlines()), 4)


class RuntimePmProbeTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("make"), "make required")
    def test_linux_68_runtime_pm_signatures(self):
        # Ubuntu 6.8 backported the one-argument declaration from Linux 6.9.
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source"
            output = Path(temporary) / "output"
            relative_header = Path("include/linux/pm_runtime.h")
            for tree in (source, output):
                (tree / relative_header).parent.mkdir(parents=True)
            old = "struct device *dev, bool ign_usage_count"
            new = "struct device *dev"
            for arguments, shadow, expects_flag in ((old, new, True), (new, old, False)):
                with self.subTest(arguments=arguments):
                    # The output tree deliberately disagrees with the source header.
                    for tree, declaration in ((source, arguments), (output, shadow)):
                        (tree / relative_header).write_text(
                            f"extern int pm_runtime_get_if_active({declaration});\n"
                        )
                    result = subprocess.run(
                        ["make", "-rR", "-s", "-f", "-", "print-flags",
                         f"srctree={source}", f"objtree={output}"],
                        cwd=output,
                        input=f"include {KBUILD.with_name('compat_probes.mk')}\n"
                              "print-flags:\n\t@echo $(ccflags-y)\n",
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    flags = result.stdout.split()
                    self.assertIn("-DNV_RS_KBUILD_PROBED", flags)
                    self.assertEqual("-DNV_RS_PM_GET_IF_ACTIVE_HAS_IGN_USAGE" in flags, expects_flag)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    if result.wasSuccessful() and result.testsRun and len(result.skipped) == result.testsRun:
        sys.exit(77)
    sys.exit(0 if result.wasSuccessful() and result.testsRun else 1)
