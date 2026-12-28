import contextlib
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools/bench_hardware_index.py"
main = runpy.run_path(str(SCRIPT))["main"]


class HardwareIndexModuleTests(unittest.TestCase):
    def test_build_inputs_use_each_arms_own_module(self):
        for baseline_has_names in (False, True):
            with self.subTest(baseline_has_names=baseline_has_names):
                self.check_staging(baseline_has_names)

    def check_staging(self, baseline_has_names):
        scope = main.__globals__
        hardware, generated = scope["SOURCES"]
        names = "src/nvidia/src/hardware/device_names.rs"
        baseline = {hardware: b"mod generated;\n", generated: b"baseline generated"}
        if baseline_has_names:
            baseline[hardware] += b"mod device_names;\n"
            baseline[names] = b"baseline names"
        candidate = {hardware: b"mod generated;\nmod device_names;\n",
                     generated: b"candidate generated", names: b"candidate names"}

        def fake_output(command, **kwargs):
            if command[:2] == ["git", "show"]:
                revision, path = command[2].split(":", 1)
                self.assertEqual(revision, "baseline-commit")
                return baseline[path]
            if command[:2] == ["git", "rev-parse"]:
                return "candidate-commit" if command[-1] == "HEAD" else "baseline-commit"
            return "synthetic rustc" if command[0] == "rustc" else "1\n" * 11

        staged = []

        def fake_build(command, **kwargs):
            directory = Path(command[-3]).parent
            staged.append({str(path.relative_to(directory)): path.read_bytes()
                           for path in directory.rglob("*.rs") if path.name != "bench.rs"})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, data in candidate.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            output = io.StringIO()
            with (patch.dict(scope, ROOT=root, run_in_process_group=fake_build),
                  patch.object(sys, "argv", [str(SCRIPT), "baseline", "--pairs", "1"]),
                  patch.object(subprocess, "check_output", side_effect=fake_output),
                  patch("os.sched_getaffinity", return_value={0}, create=True),
                  patch("os.sched_setaffinity", create=True),
                  patch("platform.platform", return_value="synthetic host"),
                  contextlib.redirect_stdout(output)):
                main()
        self.assertEqual(staged, [
            {name.removeprefix("src/nvidia/src/"): data for name, data in arm.items()}
            for arm in (baseline, candidate)
        ])
        report = json.loads(output.getvalue())
        self.assertEqual(report["baseline_sha256"], [scope["sha"](data) for data in baseline.values()])
        self.assertEqual(report["candidate_sha256"], [scope["sha"](data) for data in candidate.values()])
