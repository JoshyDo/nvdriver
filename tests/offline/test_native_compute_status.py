"""Exercise the native-compute status handling without compiling or running the fixture."""

from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class NativeComputeStatusTests(unittest.TestCase):
    def test_only_missing_headers_exit_2(self):
        source = (ROOT / "tools/test_native_compute.sh").read_text(encoding="utf-8")
        prerequisite = source[source.index("if [ ! -"):source.index("\nfi") + len("\nfi")]
        commands = source[source.index("\ncc ") + 1:]
        fakes = """
cc() { printf 'cc\\n'; return "$CC_STATUS"; }
rustc_fake() { printf 'rustc\\n'; return "$RUSTC_STATUS"; }
RUSTC=rustc_fake
HOST_RLIB_DIR=unused
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            headers = root / "headers"
            headers.mkdir()
            (headers / "clc3c0qmd.h").touch()
            fixture = root / "fixture"
            fixture.write_text('#!/bin/sh\nprintf "fixture\\n"\nexit "$FIXTURE_STATUS"\n')
            fixture.chmod(0o755)
            for name, header_dir, codes, expected, visited in (
                ("missing headers", root / "missing", (0, 0, 0), 2, []),
                ("C compiler", headers, (2, 0, 0), 1, ["cc"]),
                ("Rust compiler", headers, (0, 2, 0), 1, ["cc", "rustc"]),
                ("test binary", headers, (0, 0, 2), 1, ["cc", "rustc", "fixture"]),
                ("success", headers, (0, 0, 0), 0, ["cc", "rustc", "fixture"]),
            ):
                with self.subTest(case=name):
                    cc, rustc, fixture_status = map(str, codes)
                    result = subprocess.run(
                        ["/bin/sh", "-ec", f"{fakes}\n{prerequisite}\n{commands}"],
                        env={"OPEN_GPU_DOC_COMPUTE": str(header_dir), "TASK_OUT": tmp,
                             "CC_STATUS": cc, "RUSTC_STATUS": rustc,
                             "FIXTURE_STATUS": fixture_status},
                        capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), visited)
                    self.assertEqual(result.stderr.startswith("SKIP:"), expected == 2)


if __name__ == "__main__":
    unittest.main()
