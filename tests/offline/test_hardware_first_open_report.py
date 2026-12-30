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
                    redirect_stdout(StringIO()), self.assertRaises(SystemExit):
                exec(code, ns)
            report = json.loads((root / "reports/hardware-first-open-fake.json").read_text())
        self.assertEqual(report["error"], "earlier failure")
        self.assertEqual(report["steps"], steps)
        self.assertIn("timed out", report["kernel_log_error"])
        self.assertEqual(report["kernel_log"], [])
        self.assertEqual(run.call_args.kwargs["timeout"], 30)

    def test_line_count_fallback_requires_a_successful_initial_read(self):
        source = Path(__file__).resolve().parents[2] / "tools/run_hardware_first_open.py"
        tree = ast.parse(source.read_text())
        anchor = next(i for i, node in enumerate(tree.body)
                      if ast.unparse(node).startswith("log_marker = f"))
        start = next(i for i, node in enumerate(tree.body[anchor:], anchor)
                     if ast.unparse(node) == "failure = None")
        finish = next(i for i, node in enumerate(tree.body)
                      if ast.unparse(node).startswith("if dmesg_status != 0:"))
        target = [node for node in tree.body
                  if ast.unparse(node).startswith(("target_prefix =", "target_lines ="))]
        code = compile(ast.Module(body=[*tree.body[anchor:start], *tree.body[finish-1:finish+1], *target],
                                  type_ignores=[]), str(source), "exec")
        bdf = "0000:01:00.0"
        old = f"nvidia_rs {bdf}: inventory 000000 00000001"
        fresh = f"nvidia_rs {bdf}: inventory 000000 00000002"
        inventory = "inventory 000000 00000002"
        for marker_error, status, before, earlier, after, expected in (
            (True, 1, [], None, [old], []),
            (True, 1, ["partial"], None, ["older", old], []),
            (True, 1, [], "earlier failure", [old], []),
            (True, 0, [old], None, [old, fresh], [inventory]),
            (False, 0, [], None, [old, "nvdriver run_hardware_first_open fake 1 2", fresh], [inventory]),
        ):
            with self.subTest(marker_error=marker_error, status=status, before=before, earlier=earlier):
                marker = SimpleNamespace(write_text=lambda _: None)
                if marker_error:
                    def cannot_write(_):
                        raise PermissionError("synthetic marker failure")
                    marker.write_text = cannot_write
                reads = iter([(status, "synthetic read failure", before), (0, "", after)]
                             if marker_error else [(0, "", after)])
                ns = dict(Path=lambda _: marker, bdf=bdf, failure=earlier, report={},
                          arguments=SimpleNamespace(label="fake"), re=re,
                          os=SimpleNamespace(getpid=lambda: 1), time=SimpleNamespace(time_ns=lambda: 2),
                          kernel_log=lambda: next(reads))
                exec(code, ns)
                self.assertEqual(ns["target_lines"], expected)
                if marker_error:
                    anchor = ns["report"]["kernel_log_anchor"]
                    self.assertIn("line count" if status == 0 else "no line-count anchor", anchor)
                if status and not earlier:
                    self.assertIn("synthetic read failure", ns["failure"])
                else:
                    self.assertEqual(ns["failure"], earlier)
