import ast
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch


class BugcodeTests(unittest.TestCase):
    def test_bugcode_label_boundaries(self):
        source = Path(__file__).resolve().parents[2] / "tools/gsp_rpc_profile.py"
        with patch("subprocess.Popen", side_effect=AssertionError("external process forbidden")):
            nodes = [
                node for node in ast.parse(source.read_text()).body
                if (isinstance(node, ast.FunctionDef) and node.name in {"bugcodes", "strip_comments", "mask"})
                or (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id in {"LITERAL", "LEXEME"})
            ]
            namespace = {"Path": Path, "re": re}
            exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), namespace)
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                header = root / "src/nvidia/generated/g_os_nvoc.h"
                header.parent.mkdir(parents=True)
                header.write_text('#define OS_BUG_CHECK_BUGCODE_STR \\\n'
                                  '{ "First", /* "Old", */ "Reserved", "Reserved" }\n')
                self.assertEqual(namespace["bugcodes"](root), ["First", "Reserved", "Reserved"])
                header.write_text('#define OS_BUG_CHECK_BUGCODE_STR \\\n'
                                  '{ "path//tail", "/* marker } */", "Last" }\n')
                self.assertEqual(namespace["bugcodes"](root), ["path//tail", "/* marker } */", "Last"])
