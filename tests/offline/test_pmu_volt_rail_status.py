"""Exercise verbatim GV100 VOLT_RAIL status and load callers with scripted IO."""

from pathlib import Path
import re
import unittest

if __package__:
    from ._pmu_bringup_harness import BRINGUP_RS, compile_and_run
else:
    from _pmu_bringup_harness import BRINGUP_RS, compile_and_run

FUNCTIONS = [
    "pmu_write_copy_out",
    "pmu_send_built",
    "pmu_status_record",
    "runtime_pmu_power_poll_status",
    "pmu_power_read",
    "pmu_log_halt_icd",
    "pmu_handle_halted_cpuctl",
    "pmu_handle_if_halted",
    "pmu_stage_volt_group",
    "pmu_encode_rpc_status",
    "pmu_finish_rpc_status",
    "pmu_acquire_fixed_surface",
    "pmu_acquire_voltage_authority",
    "read_vid0_pwm_pair",
    "pmu_read_vid_pwm",
    "pmu_exec_boardobjgrp_rpc",
    "pmu_exec_unit_grp_rpc",
    "pmu_exec_volt_grp_rpc",
    "runtime_pmu_therm_load",
    "runtime_pmu_volt_rail_status",
    "runtime_pmu_volt_get_live_uv",
    "pmu_exec_live_volt_set",
    "runtime_pmu_volt_step_live",
    "runtime_pmu_volt_ask",
    "runtime_pmu_volt_load",
    "runtime_pmu_volt_init_and_scale",
    "runtime_pmu_volt_restore_to",
]


def extract_production(bringup_path: Path) -> str:
    source = bringup_path.read_text(encoding="utf-8")
    chunks = []
    for name in dict.fromkeys((*FUNCTIONS, "pmu_send_built")):
        marker = f"fn {name}("
        start = source.index(marker)
        end = source.index("\n}", start) + 2
        body = source[start:end]
        body = body.replace("crate::clock::", "clock::")
        if name == "pmu_read_vid_pwm":
            # The host fixture owns its registers. The kernel PmuIo borrows them.
            body = body.replace("read_vid0_pwm_pair(io.registers)", "read_vid0_pwm_pair(&mut io.registers)")
        body = body.replace(
            "field!(io, transport).has_failed()",
            "io.state.transport.borrow().has_failed()",
        )
        body = body.replace(
            "field!(io, volt_pacing).due(",
            "io.state.volt_pacing.borrow().due(",
        )
        body = re.sub(r"unsafe \{\s*(nv_rs_[^}]*?);\s*\};", r"\1;", body, flags=re.S)
        body = re.sub(r"unsafe \{\s*(nv_rs_[^}]*?)\s*\}", r"\1", body, flags=re.S)
        chunks.append(body)
    return "\n\n".join(chunks) + "\n"


class VoltRailStatusCallerTests(unittest.TestCase):
    def test_volt_rail_status_callers(self):
        production = extract_production(BRINGUP_RS)
        harness = Path(__file__).with_suffix(".rs").read_text(encoding="utf-8")
        compile_and_run(
            harness.replace("/* PRODUCTION */", production),
            "volt_rail_status",
            test_args=("--test-threads=1",),
        )


if __name__ == "__main__":
    unittest.main()
