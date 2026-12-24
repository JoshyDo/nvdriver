"""Shared rustc compile-and-run helper for offline pmu_bringup.rs tests."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
BRINGUP_RS = ROOT / "src/nvidia/kernel/pmu_bringup.rs"


def compile_and_run(source: str, stem: str, *, test_args: tuple[str, ...] = ()) -> None:
    libs = subprocess.check_output(
        [sys.executable, "tools/ensure_host_rlibs.py"], cwd=ROOT, text=True
    ).strip()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"{stem}.rs"
        path.write_text(source, encoding="utf-8")
        runner = path.with_suffix("")
        subprocess.run([
            os.environ.get("RUSTC", "rustc"), "--edition=2024", "--test", "-Dwarnings",
            "-L", f"dependency={libs}", "--extern", f"nv_rs_abi={libs}/libnv_rs_abi.rlib",
            "--extern", f"nv_rs_core={libs}/libnv_rs_core.rlib", path, "-o", runner,
        ], cwd=ROOT, check=True)
        subprocess.run([runner, *test_args], check=True)
