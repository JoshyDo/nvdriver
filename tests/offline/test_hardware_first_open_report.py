import ast
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class FirstOpenReportTests(unittest.TestCase):
    def test_baseline_requires_matching_full_bdf(self):
        source = Path(__file__).resolve().parents[2] / "tools/run_hardware_first_open.py"
        tree = ast.parse(source.read_text())
        start = next(i for i, node in enumerate(tree.body)
                     if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "baseline_path")
        end = next(i for i in range(start, len(tree.body))
                   if isinstance(tree.body[i], ast.If)
                   and "static_register_mismatches" in ast.unparse(tree.body[i]))
        code = compile(ast.Module(body=tree.body[start:end + 1], type_ignores=[]), str(source), "exec")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "reports/hardware-inventory-original-b3.json"
            path.parent.mkdir()
            for pci, matches in (("0000:b3:00.0", True), ("0001:b3:00.0", False),
                                 ("0000:b3:00.1", False), (None, False)):
                with self.subTest(pci=pci):
                    capture = {"inventory": {"000000": "140000a1"}}
                    if pci is not None:
                        capture["pci"] = pci
                    path.write_text(json.dumps(capture))
                    report = {}
                    exec(code, dict(ROOT=root, json=json, bdf="0000:b3:00.0",
                                    inventory={"000000": "140000a2"}, report=report))
                    if matches:
                        self.assertEqual(report["original_baseline"], str(path.relative_to(root)))
                        self.assertEqual(report["static_register_mismatches"], {
                            "000000": {"original": "140000a1", "replacement": "140000a2"},
                        })
                    else:
                        self.assertEqual(report, {})

    def test_dmesg_timeout_preserves_earlier_failure_in_saved_report(self):
        # Skip the hardware setup and run only the final dmesg and report path.
        source = Path(__file__).resolve().parents[2] / "tools/run_hardware_first_open.py"
        text = source.read_text()
        tree = ast.parse(text)
        probe = next(node for node in tree.body
                     if isinstance(node, ast.FunctionDef) and node.name == "kernel_log")
        finish = next(i for i, node in enumerate(tree.body)
                      if ast.unparse(node).splitlines()[0] in
                      {"try:", "dmesg_status, dmesg_error, lines = kernel_log()"}
                      and "dmesg_status, dmesg_error, lines = kernel_log()" in ast.unparse(node))
        code = compile(ast.Module(body=[probe, *tree.body[finish:]], type_ignores=[]), str(source), "exec")
        timeout = subprocess.TimeoutExpired(["dmesg"], 30)
        steps = [{"command": ["restore"], "exit_code": 0}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "reports").mkdir()
            ns = dict(subprocess=subprocess, PROBE_TIMEOUT=30, re=re, json=json,
                      ROOT=root, failure="earlier failure", report={"steps": steps},
                      bdf="0000:01:00.0", arguments=SimpleNamespace(bringup=0, label="fake", bringup_bar1=False),
                      driver=lambda: "nvidia", Path=lambda _: root / "not-loaded")
            with patch.object(subprocess, "run", side_effect=timeout) as run, \
                    redirect_stdout(StringIO()) as stdout, self.assertRaises(SystemExit):
                exec(code, ns)
            report = json.loads((root / "reports/hardware-first-open-fake.json").read_text())
        self.assertEqual(report["error"], "earlier failure")
        self.assertEqual(report["steps"], steps)
        self.assertIn("timed out", report["kernel_log_error"])
        self.assertEqual(report["kernel_log"], [])
        self.assertIn("static comparison skipped", stdout.getvalue())
        self.assertNotIn("static mismatches 0", stdout.getvalue())
        self.assertEqual(run.call_args.kwargs["timeout"], 30)
