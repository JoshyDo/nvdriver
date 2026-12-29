import argparse
import ast
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest


class HeadRecheckTests(unittest.TestCase):
    def test_unverifiable_head_prevents_label_writes(self):
        path = Path(__file__).resolve().parents[2] / "tools/pr_labels.py"
        tree = ast.parse(path.read_text())
        tree.body = [node for node in tree.body
                     if isinstance(node, (ast.Assign, ast.ClassDef, ast.FunctionDef))]
        code = compile(tree, str(path), "exec")
        for reply, status in (("", 0), ("null", 0), ("invalid head", 0), (None, 1)):
            with self.subTest(reply=reply):
                reads = []
                responses = {
                    "repos/fake/repo/labels": '{"name":"size/XS"}\n{"name":"area/tools"}',
                    "repos/fake/repo/pulls?state=open&per_page=100": '{"number":7,"sha":"old-head"}',
                    "repos/fake/repo/pulls/7/files": '{"filename":"tools/a.py","additions":1}',
                    "repos/fake/repo/issues/7/labels": '{"name":"size/S"}',
                }

                def fake_gh(args):
                    self.assertNotIn("-f", args, "unexpected label addition")
                    self.assertNotIn("-X", args, "unexpected label removal")
                    endpoint = next(arg for arg in args if arg.startswith("repos/"))
                    if args[-1] == ".head.sha":
                        reads.append(endpoint)
                        if reply is None:
                            raise subprocess.CalledProcessError(1, args, stderr="head lookup failed")
                        return reply
                    if args[-1] == ".changed_files":
                        return "1"
                    return responses[endpoint]

                scope = dict(argparse=argparse, json=json, subprocess=subprocess, sys=sys,
                             __doc__="PR label test")
                exec(code, scope)
                scope["_gh"] = fake_gh
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(scope["main"](
                        ["--repo", "fake/repo", "--head-sha", "old-head", "--apply"]), status)
                self.assertEqual(reads, ["repos/fake/repo/pulls/7"])
