import ast
from pathlib import Path
import unittest
from unittest.mock import Mock, patch


class DriverProfileIdentityTests(unittest.TestCase):
    def test_renderer_rejects_facts_from_another_release(self):
        source = Path(__file__).resolve().parents[2] / "tools/driver_profile.py"
        with patch("subprocess.Popen", side_effect=AssertionError("external process forbidden")):
            renderer = next(
                node for node in ast.parse(source.read_text()).body
                if isinstance(node, ast.FunctionDef) and node.name == "render_profile"
            )
            load = Mock(side_effect=[{"identity": {"version": "620.85.02"}}, {}])
            namespace = {
                "load": load,
                "die": Mock(side_effect=SystemExit),
            }
            exec(compile(ast.Module(body=[renderer], type_ignores=[]), str(source), "exec"), namespace)
            with self.assertRaises(SystemExit):
                namespace["render_profile"]("620.73.04")
            namespace["die"].assert_called_once_with("620.73.04: facts.json is for 620.85.02")
