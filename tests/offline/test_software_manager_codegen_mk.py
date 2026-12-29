import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MK = ROOT / "tests/software-manager/codegen.mk"


SUBPROCESS_TIMEOUT = 30


class TestSoftwareManagerCodegenMk(unittest.TestCase):
    def test_missing_rustc_fails_loudly_instead_of_false_green(self):
        with tempfile.TemporaryDirectory() as empty_home:
            env = {
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "HOME": empty_home,
                "CARGO_HOME": str(Path(empty_home) / "no-cargo"),
            }
            proc = subprocess.run(
                [
                    "make",
                    "-f",
                    str(MK),
                    "RUSTC=",
                    f"RUST_BUILD_PRODUCT_RECEIPT={Path(empty_home) / 'build-product' / 'config.json'}",
                ],
                cwd=empty_home,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=SUBPROCESS_TIMEOUT,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("rustc not found", proc.stderr)

    def test_resolves_rustup_inside_repo_root_from_external_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "bin"
            fake_bin.mkdir()
            recorded = Path(tmp) / "rustup_cwd.txt"
            fake_rustup = fake_bin / "rustup"
            fake_rustup.write_text(
                f'#!/bin/sh\npwd > "{recorded}"\necho "{fake_bin}/fake-rustc"\n'
            )
            fake_rustup.chmod(0o755)
            env = {
                "PATH": f"{fake_bin}:/usr/local/bin:/usr/bin:/bin",
                "HOME": tmp,
                "CARGO_HOME": tmp,
            }
            proc = subprocess.run(
                [
                    "make",
                    "-n",
                    "-f",
                    str(MK),
                    f"RUST_BUILD_PRODUCT_RECEIPT={Path(tmp) / 'build-product' / 'config.json'}",
                ],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=SUBPROCESS_TIMEOUT,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(Path(recorded.read_text().strip()).resolve(), ROOT.resolve())
            self.assertIn(f'"{fake_bin}/fake-rustc"', proc.stdout)

            commands_by_output = {}
            for line in proc.stdout.splitlines():
                if " -o " in line or " --report " in line:
                    args = shlex.split(line)
                    pairs = list(zip(args, args[1:]))
                    for flag, value in pairs:
                        if flag in ("-o", "--report"):
                            commands_by_output[flag, value] = pairs
            out = ROOT / "target/software-manager/codegen"
            for name in ("libnv_rs_abi.rlib", "libnv_rs_core.rlib", "audit.a", "audit.o"):
                with self.subTest(output=name):
                    self.assertIn(("-o", str(out / name)), commands_by_output)
            report = ROOT / "reports/software-manager-production-codegen.json"
            self.assertIn(("--report", str(report)), commands_by_output)

            abi = ("--extern", f"nv_rs_abi={out / 'libnv_rs_abi.rlib'}")
            self.assertIn(abi, commands_by_output["-o", str(out / "libnv_rs_core.rlib")])
            audit_args = commands_by_output["-o", str(out / "audit.a")]
            self.assertIn(abi, audit_args)
            self.assertIn(("--extern", f"nv_rs_core={out / 'libnv_rs_core.rlib'}"), audit_args)
            self.assertIn(
                ("--object", str(out / "audit.o")), commands_by_output["--report", str(report)]
            )

    def test_uses_toolchain_vars_and_quotes_rustc(self):
        text = MK.read_text()
        self.assertIn('"$(RUSTC)"', text)
        self.assertIn("$(LD) -r", text)
        self.assertIn("$(OBJCOPY) --remove-section", text)
        self.assertIn("rm -f $(TASK_OUT)/libnv_rs_abi.rlib", text)


if __name__ == "__main__":
    unittest.main()
