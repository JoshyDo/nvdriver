import ast
from pathlib import Path
import unittest
from unittest.mock import patch


class ProfileFactsOrderTests(unittest.TestCase):
    def test_profile_fields_render_in_canonical_order(self):
        source = Path(__file__).resolve().parents[2] / "tools/driver_profile.py"
        with patch("subprocess.Popen", side_effect=AssertionError("external process forbidden")):
            nodes = [
                node for node in ast.parse(source.read_text()).body
                if (isinstance(node, ast.FunctionDef) and node.name in {"nest", "render_struct"})
                or (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == "STRUCTS")
            ]
            namespace = {}
            exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), namespace)
            fields = {
                "layout.fmc.boot_gsp_rm_params": 4,
                "layout.fmc.bytes": 256,
                "layout.fw_heap.client_alloc_size": 16,
            }
            normal = namespace["nest"](fields)
            reversed_keys = namespace["nest"](dict(reversed(fields.items())))
            render = namespace["render_struct"]
            self.assertEqual(render("layout", normal["layout"], 8),
                             render("layout", reversed_keys["layout"], 8))
