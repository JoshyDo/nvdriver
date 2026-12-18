#!/usr/bin/env python3
"""Disposable VFIO guest A/B runner for #618 Tier 2 (GV100 eviction and promotion).

Compiles tools/vm/gtt_evict_probe.c, runs two fresh disposable VFIO guests via
tools/vm/run_vfio_guest.py on one isolated V100:
  - Control: gtt=1 gtt_evict=0 NVreg_GTTsize=64 vram_limit_mb=2048
  - Test:    gtt=1 gtt_evict=1 NVreg_GTTsize=64 vram_limit_mb=2048
and compares the parsed probe results (and any kernel CE/backing trace markers)
across both arms.

By default this script refuses to run if the host has an oops taint bit (128) or
any D-state nv_open_q/nvidia task. Keep logs in --out-dir on failure.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parents[2]
PROBE_SRC = ROOT / "tools/vm/gtt_evict_probe.c"
VFIO_RUNNER = ROOT / "tools/vm/run_vfio_guest.py"

KV_RE = re.compile(r"([A-Za-z0-9_]+)=([^\s]+)")
FATAL_DMESG_RE = re.compile(
    r"(?:NVRM: Xid|nvidia_rs:.*Xid|BUG:|Oops:|Call Trace:|Kernel panic)", re.IGNORECASE
)


def check_host_preflight(
    taint_path: Path = Path("/proc/sys/kernel/tainted"),
    ps_output: Optional[str] = None,
) -> None:
    """Refuse GPU access if the host kernel has oops bit 128 or D-state nvidia tasks."""
    try:
        taint = int(taint_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"cannot read host taint ({taint_path}): {exc}") from exc
    if taint & 128:
        raise RuntimeError(f"host kernel has oops taint bit set ({taint}); aborting GPU test")

    if ps_output is None:
        res = subprocess.run(
            ["ps", "-eo", "stat,comm"],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        ps_output = res.stdout
    stuck = [
        line.strip()
        for line in ps_output.splitlines()
        if re.match(r"^D\S*\s+.*(nv_open_q|nvidia)", line.strip())
    ]
    if stuck:
        raise RuntimeError("D-state nvidia task detected on host:\n" + "\n".join(stuck))


def build_modparams(
    *,
    gtt_evict: int,
    gtt_size_mb: int = 64,
    vram_limit_mb: int = 2048,
) -> str:
    if gtt_evict not in (0, 1):
        raise ValueError(f"gtt_evict must be 0 or 1, got {gtt_evict}")
    if gtt_size_mb <= 0 or vram_limit_mb <= 0:
        raise ValueError("gtt_size_mb and vram_limit_mb must be positive")
    return f"gtt=1 gtt_evict={gtt_evict} NVreg_GTTsize={gtt_size_mb} vram_limit_mb={vram_limit_mb}"


def build_guest_cmd(
    probe_guest_path: str,
    *,
    mode: str,
    grant_mib: int = 32,
    max_fillers: int = 128,
    probe_timeout_s: int = 60,
) -> str:
    if grant_mib <= 0 or max_fillers <= 0 or probe_timeout_s <= 0:
        raise ValueError("grant_mib, max_fillers, and probe_timeout_s must be positive")
    probe_argv = shlex.join(
        [
            probe_guest_path,
            "--mode",
            mode,
            "--grant-mib",
            str(grant_mib),
            "--max-fillers",
            str(max_fillers),
        ]
    )
    return (
        'echo "GUEST_PREFLIGHT taint=$(cat /proc/sys/kernel/tainted) '
        'ps_d=$(ps -eo stat,comm 2>/dev/null | grep -E "^D.*(nv_open_q|nvidia)" | wc -l)"; '
        f"timeout {int(probe_timeout_s)} {probe_argv}; rc=$?; "
        'echo "PROBE_RC=$rc"; '
        'dmesg | grep -E "GTT_EVICT_PROBE_|NV618_|Xid|BUG:|Oops|WARNING:" | tail -n 160; '
        '[ "$rc" -eq 0 ]'
    )


def _parse_kv(line: str) -> Dict[str, str]:
    return {m.group(1): m.group(2) for m in KV_RE.finditer(line)}


def parse_probe_log(text: str) -> Dict[str, Any]:
    """Extract GTT_EVICT_PROBE_* markers and health signals from a guest serial.log."""
    parsed: Dict[str, Any] = {
        "rmmod_ok": False,
        "run_end_rc": None,
        "fatal_lines": [],
        "markers": {},
        "trace_events": [],
    }
    for raw in text.splitlines():
        line = raw.strip()
        if "NV_RS_VFIO_RMMOD_OK" in line:
            parsed["rmmod_ok"] = True
        m_end = re.search(r"NV_RS_VFIO_RUN_END rc=(-?\d+)", line)
        if m_end:
            parsed["run_end_rc"] = int(m_end.group(1))
        if FATAL_DMESG_RE.search(line) and "GTT_EVICT_PROBE_" not in line:
            parsed["fatal_lines"].append(line)

        m_probe = re.search(r"(GTT_EVICT_PROBE_[A-Z0-9_]+)\s*(.*)", line)
        if m_probe:
            tag, rest = m_probe.group(1), m_probe.group(2)
            # Prefer clean timestamped kernel-log lines over interleaved stdout fragments.
            if tag not in parsed["markers"] or raw.lstrip().startswith("["):
                parsed["markers"][tag] = _parse_kv(rest)

        if "NV618_TRACE:" in line or "NV618_GTT:" in line:
            parsed["trace_events"].append(line)

    return parsed


def evaluate_arm(name: str, parsed: Dict[str, Any], expect_reuse: bool) -> Dict[str, Any]:
    """Validate one guest run (control or test) from parsed serial.log markers."""
    errors: List[str] = []
    markers = parsed["markers"]

    if parsed["fatal_lines"]:
        errors.append(f"{name}: fatal kernel log lines detected ({len(parsed['fatal_lines'])})")
    if not parsed["rmmod_ok"]:
        errors.append(f"{name}: missing NV_RS_VFIO_RMMOD_OK")
    if parsed["run_end_rc"] != 0:
        errors.append(f"{name}: guest run rc={parsed['run_end_rc']} (expected 0)")

    done = markers.get("GTT_EVICT_PROBE_DONE")
    if not done or done.get("rc") != "0":
        errors.append(f"{name}: GTT_EVICT_PROBE_DONE missing or rc!=0 ({done})")
    else:
        try:
            taint_end = int(done.get("taint_end", "128"))
        except ValueError:
            errors.append(f"{name}: malformed taint_end={done.get('taint_end')!r}")
        else:
            if (taint_end & 128) != 0:
                errors.append(f"{name}: guest kernel oops taint bit set (taint_end={taint_end})")

    step1 = markers.get("GTT_EVICT_PROBE_STEP1_A", {})
    step3_b = markers.get("GTT_EVICT_PROBE_STEP3_B", {})
    step5_map = markers.get("GTT_EVICT_PROBE_STEP5_GPU_MAP_A", {})
    step6_hash = markers.get("GTT_EVICT_PROBE_STEP6_HASH", {})

    if not step1 or not step3_b or not step5_map or not step6_hash:
        errors.append(f"{name}: incomplete probe sequence (missing step markers)")
    else:
        if expect_reuse:
            if (
                step3_b.get("reused_a_extent") != "1"
                or step3_b.get("phys") != "2"
                or not step1.get("offset")
                or step3_b.get("offset") != step1.get("offset")
            ):
                errors.append(
                    f"{name}: expected B to reuse A's contiguous VRAM extent "
                    f"(A offset={step1.get('offset')}, B offset={step3_b.get('offset')} phys={step3_b.get('phys')})"
                )
        else:
            if step3_b.get("phys") != "1" or step3_b.get("reused_a_extent") != "0":
                errors.append(
                    f"{name}: expected B to spill to non-contiguous GTT on control "
                    f"(got offset={step3_b.get('offset')} phys={step3_b.get('phys')})"
                )
        if step5_map.get("st") != "0x0":
            errors.append(f"{name}: first GPU map (0x57) of A failed (st={step5_map.get('st')})")
        if (
            step6_hash.get("match") != "1"
            or step6_hash.get("diff_words") != "0"
            or not step6_hash.get("sha256_before")
            or step6_hash.get("sha256_before") != step6_hash.get("sha256_after")
        ):
            errors.append(f"{name}: SHA-256 mismatch ({step6_hash})")

    return {
        "arm": name,
        "passed": len(errors) == 0,
        "errors": errors,
        "gpu": markers.get("GTT_EVICT_PROBE_GPU", {}),
        "a": step1,
        "b": step3_b,
        "gpu_map_a": step5_map,
        "hash": step6_hash,
        "done": done or {},
        "has_kernel_trace": len(parsed["trace_events"]) > 0,
    }


def evaluate_runs(control_log: str, test_log: str) -> Dict[str, Any]:
    ctrl = evaluate_arm("control", parse_probe_log(control_log), expect_reuse=False)
    test = evaluate_arm("test", parse_probe_log(test_log), expect_reuse=True)
    return {
        "passed": ctrl["passed"] and test["passed"],
        "control": ctrl,
        "test": test,
        "note": (
            "Kernel CE/commit trace lines captured."
            if test["has_kernel_trace"]
            else "Userspace RM-only check passed; for full Tier 2 sign-off confirm "
            "completed CE copies and commit_eviction via trace instrumentation or ftrace."
        ),
    }


def compile_probe(dst_dir: Path, src: Path = PROBE_SRC) -> Path:
    dst_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(dst_dir, 0o755)
    out_bin = dst_dir / "gtt_evict_probe"
    subprocess.run(
        ["gcc", "-O2", "-Wall", "-Wextra", "-Werror", "-static", str(src), "-o", str(out_bin)],
        check=True,
        timeout=60,
    )
    os.chmod(out_bin, 0o755)
    subprocess.run([str(out_bin), "--self-check"], check=True, timeout=15)
    return out_bin


def run_guest_arm(
    *,
    bdf: str,
    probe_dir: Path,
    probe_bin: Path,
    out_dir: Path,
    mode: str,
    modparams: str,
    grant_mib: int,
    max_fillers: int,
    probe_timeout_s: int,
    vm_timeout_s: int,
) -> Path:
    guest_cmd = build_guest_cmd(
        str(probe_bin),
        mode=mode,
        grant_mib=grant_mib,
        max_fillers=max_fillers,
        probe_timeout_s=probe_timeout_s,
    )
    cmd = [
        sys.executable,
        str(VFIO_RUNNER),
        "--bdf",
        bdf,
        "--driver",
        "rust",
        "--timeout",
        str(vm_timeout_s),
        "--out-dir",
        str(out_dir),
        "--home-mount",
        str(probe_dir),
        "--modparams",
        modparams,
        "--cmd",
        guest_cmd,
    ]
    subprocess.run(cmd, check=False, timeout=vm_timeout_s + 45)
    serial = out_dir / "serial.log"
    if not serial.exists():
        raise RuntimeError(f"{mode} guest produced no serial.log at {serial}")
    return serial


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Run #618 Tier 2 Control (gtt_evict=0) vs Test (gtt_evict=1) VFIO guests on an isolated V100"
    )
    ap.add_argument("--bdf", required=True, help="Isolated V100 PCI BDF (e.g. 0000:08:00.0)")
    ap.add_argument("--vram-limit-mb", type=int, default=2048, help="vram_limit_mb module parameter (default: 2048)")
    ap.add_argument("--gtt-size-mb", type=int, default=64, help="NVreg_GTTsize module parameter in MiB (default: 64)")
    ap.add_argument("--grant-mib", type=int, default=32, help="Per-grant size in MiB (default: 32)")
    ap.add_argument("--max-fillers", type=int, default=128, help="Max filler grants before failing (default: 128)")
    ap.add_argument("--probe-timeout", type=int, default=60, help="Guest probe timeout in seconds (default: 60)")
    ap.add_argument("--vm-timeout", type=int, default=120, help="QEMU wall-clock timeout in seconds (default: 120)")
    ap.add_argument(
        "--out-dir",
        default=None,
        help="Base output directory under /var/tmp (must not exist yet; default: mkdtemp under /var/tmp)",
    )
    args = ap.parse_args(argv)

    check_host_preflight()

    if args.out_dir:
        base_out = Path(args.out_dir)
        base_out.mkdir(parents=True, exist_ok=False)
    else:
        base_out = Path(tempfile.mkdtemp(prefix=f"vfio-618-{int(time.time())}-", dir="/var/tmp"))
    os.chmod(base_out, 0o755)

    probe_dir = base_out / "probe-bin"
    probe_bin = compile_probe(probe_dir)

    ctrl_params = build_modparams(
        gtt_evict=0, gtt_size_mb=args.gtt_size_mb, vram_limit_mb=args.vram_limit_mb
    )
    test_params = build_modparams(
        gtt_evict=1, gtt_size_mb=args.gtt_size_mb, vram_limit_mb=args.vram_limit_mb
    )

    ctrl_serial = run_guest_arm(
        bdf=args.bdf,
        probe_dir=probe_dir,
        probe_bin=probe_bin,
        out_dir=base_out / "control",
        mode="control",
        modparams=ctrl_params,
        grant_mib=args.grant_mib,
        max_fillers=args.max_fillers,
        probe_timeout_s=args.probe_timeout,
        vm_timeout_s=args.vm_timeout,
    )
    check_host_preflight()
    test_serial = run_guest_arm(
        bdf=args.bdf,
        probe_dir=probe_dir,
        probe_bin=probe_bin,
        out_dir=base_out / "test",
        mode="test",
        modparams=test_params,
        grant_mib=args.grant_mib,
        max_fillers=args.max_fillers,
        probe_timeout_s=args.probe_timeout,
        vm_timeout_s=args.vm_timeout,
    )

    summary = evaluate_runs(
        ctrl_serial.read_text(encoding="utf-8", errors="replace"),
        test_serial.read_text(encoding="utf-8", errors="replace"),
    )
    summary["out_dir"] = str(base_out)
    summary["control_log"] = str(ctrl_serial)
    summary["test_log"] = str(test_serial)
    (base_out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
