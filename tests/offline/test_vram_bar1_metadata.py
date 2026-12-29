import ast
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class VramBar1MetadataTests(unittest.TestCase):
    def test_unavailable_bar1_does_not_discard_environment(self):
        source = Path(__file__).resolve().parents[2] / "tools/vram_overcommit.py"
        gpu = "GPU-12345678-9abc-4def-8123-456789abcdef"
        listing = f"GPU 0: Example (UUID: {gpu})\n"
        row = "Example, 580, 8000, 0, 0, 8000, 4, 16"
        cases = (
            ("BAR1 Memory Usage\n    Total : 256 MiB\n", "256 MiB"),
            ("FB Memory Usage\n    Total : 8000 MiB\n", None),
            ("BAR1 Memory Usage\n    Total : N/A\n", None),
            (subprocess.CalledProcessError(1, ["nvidia-smi"]), None),
            (subprocess.TimeoutExpired(["nvidia-smi"], 20), None),
        )
        with patch("subprocess.Popen", side_effect=AssertionError("external process forbidden")):
            nodes = [
                node for node in ast.parse(source.read_text()).body
                if (isinstance(node, ast.FunctionDef) and node.name == "environment")
                or (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == "SMI")
            ]
            namespace = dict(re=re, sys=sys, subprocess=subprocess,
                             pathlib=SimpleNamespace(Path=lambda _: SimpleNamespace(read_text=lambda: "module\n")),
                             os=SimpleNamespace(uname=lambda: SimpleNamespace(release="kernel")))
            exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), namespace)
            for bar1, expected in cases:
                with self.subTest(bar1=bar1):
                    namespace["output"] = Mock(side_effect=[listing, row, bar1])
                    self.assertEqual(namespace["environment"](), {
                        **dict(zip(namespace["SMI"], (value.strip() for value in row.split(",")))),
                        "uuid": gpu, "module": "module", "kernel": "kernel", "bar1_total": expected,
                    })
