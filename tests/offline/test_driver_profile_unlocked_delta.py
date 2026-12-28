import ast
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch


class UnlockedDeltaTests(unittest.TestCase):
    def test_removal_and_addition_appear_in_both_report_formats(self):
        source = Path(__file__).resolve().parents[2] / "tools/driver_profile.py"
        names = {"rpc_items", "item", "evidence_digest", "render_report"}
        old = {"functions": {}, "events": {}, "dispatch": [], "bootup_unlocked": ["READY"]}
        new = dict(old, bootup_unlocked=[])
        with patch("subprocess.Popen", side_effect=AssertionError("external process forbidden")):
            nodes = [
                node for node in ast.parse(source.read_text()).body
                if isinstance(node, ast.FunctionDef) and node.name in names
                or isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "SECTIONS"
            ]
            namespace = dict(json=json, hashlib=hashlib, load_rpc={"old": old, "new": new}.__getitem__,
                             gsp_event_lists=lambda: None, fixed_functions=set)
            exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), namespace)
            for base, release, change in (("old", "new", "removed from"), ("new", "old", "added to")):
                with self.subTest(change=change):
                    items = json.loads(json.dumps(namespace["rpc_items"](release, base)))
                    self.assertEqual(len(items), 1)
                    entry = items[0]
                    self.assertEqual(entry["id"], "rpc:bootup-unlocked:READY")
                    self.assertIn(change, entry["text"])
                    markdown = namespace["render_report"](release, base, items)
                    self.assertIn(entry["text"], markdown)
                    self.assertIn(entry["evidence"], markdown)
