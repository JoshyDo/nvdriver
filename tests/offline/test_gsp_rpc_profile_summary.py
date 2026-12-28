import ast
from pathlib import Path
import unittest
from unittest.mock import patch


class RpcSummaryTests(unittest.TestCase):
    def test_shared_handler_preserves_event_names_and_rejects_undefined_references(self):
        source = Path(__file__).resolve().parents[2] / "tools/gsp_rpc_profile.py"
        with patch("subprocess.Popen", side_effect=AssertionError("external process forbidden")):
            nodes = [node for node in ast.parse(source.read_text()).body
                     if isinstance(node, ast.FunctionDef) and node.name == "extract"]
            entries = [{"event": name, "handler": "shared", "structure": None} for name in ("A", "B")]
            events = {"A": 1, "B": 2, "NUM_EVENTS": 3}
            unlocked = ["B"]
            namespace = {
                "Path": Path, "enums": lambda _: ({"NUM_FUNCTIONS": 0}, events),
                "dispatch": lambda _: (entries, unlocked), "Layouts": lambda _: None,
                "SENT": (), "ENUM_VALUES": {}, "bugcodes": lambda _: [], "boot": lambda _: {},
                "die": self.fail_extraction,
            }
            exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), namespace)
            extract = namespace["extract"]
            profile = extract(Path("synthetic"))
            self.assertEqual([row["event"] for row in profile["dispatch"]], ["A", "B"])
            self.assertEqual(profile["bootup_unlocked"], ["B"])
            self.assertEqual(profile["events"]["NUM_EVENTS"], 3)
            unlocked.append("UNDEFINED_UNLOCKED")
            del events["B"]
            with self.assertRaisesRegex(SystemExit, "event references without enum definitions: B, UNDEFINED_UNLOCKED"):
                extract(Path("synthetic"))

    @staticmethod
    def fail_extraction(message):
        raise SystemExit(message)
