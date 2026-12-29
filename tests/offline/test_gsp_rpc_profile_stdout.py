import argparse
import ast
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class RpcProfileOutputTests(unittest.TestCase):
    def test_base_status_does_not_pollute_extraction_json(self):
        source = Path(__file__).resolve().parents[2] / "tools/gsp_rpc_profile.py"
        main = next(node for node in ast.parse(source.read_text()).body
                    if isinstance(node, ast.FunctionDef) and node.name == "main")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            baseline = root / "baseline.json"
            baseline.write_text("{}")
            output = root / "base.rs"
            extraction = root / "extracted.json"
            namespace = dict(argparse=argparse, json=json, sys=sys, Path=Path, ROOT=root,
                             BASE_JSON=baseline, BASE_RS=output,
                             extract=lambda _: {"fixture": True}, render_base=lambda _: "rust")
            exec(compile(ast.Module(body=[main], type_ignores=[]), str(source), "exec"), namespace)
            cases = (
                (["--base", "--check"], "ok", False),
                (["--base", "--check", "--root", "fixture", "--out", str(extraction)], "ok", False),
                (["--base", "--root", "fixture"], "wrote", True),
                (["--base", "--check", "--root", "fixture"], "ok", True),
            )
            for args, status, json_stdout in cases:
                with self.subTest(args=args):
                    output.write_text("rust" if "--check" in args else "stale")
                    stdout, stderr = StringIO(), StringIO()
                    with patch.object(sys, "argv", [source.name, *args]), \
                            patch.object(subprocess, "run",
                                         return_value=SimpleNamespace(returncode=0, stdout="rust")), \
                            redirect_stdout(stdout), redirect_stderr(stderr):
                        self.assertEqual(namespace["main"](), 0)
                    if json_stdout:
                        self.assertEqual(json.loads(stdout.getvalue()), {"fixture": True})
                        self.assertEqual(stderr.getvalue(), f"{status} base.rs\n")
                    else:
                        self.assertEqual(stdout.getvalue(), f"{status} base.rs\n")
                        self.assertEqual(stderr.getvalue(), "")
            self.assertEqual(json.loads(extraction.read_text()), {"fixture": True})


if __name__ == "__main__":
    unittest.main()
