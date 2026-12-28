import ast
import json
from pathlib import Path
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/thread_registry_rea.py"
tree = ast.parse(SCRIPT.read_text(), filename=str(SCRIPT))
# Importing the script would start a connection; execute only the pure decoder.
node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "decode")
namespace = {"json": json}
exec(compile(ast.Module(body=[node], type_ignores=[]), str(SCRIPT), "exec"), namespace)
decode = namespace["decode"]


class DecodeTests(unittest.TestCase):
    def test_requires_json_text_when_structured_content_is_absent(self):
        for result in ({}, {"content": []}, {"content": [{"type": "image"}]},
                       {"content": [{"type": "text", "text": " "}]}):
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, "no JSON text content"):
                decode(result)

    def test_decodes_one_json_document_across_text_parts(self):
        self.assertEqual(decode({"content": [
            {"type": "text", "text": '{"evidence_id":'},
            {"type": "image"},
            {"type": "text", "text": '"synthetic"}'},
        ]}), {"evidence_id": "synthetic"})

    def test_does_not_silently_discard_a_second_document(self):
        with self.assertRaises(json.JSONDecodeError):
            decode({"content": [{"type": "text", "text": "{}"}] * 2})

    def test_prefers_structured_content_even_when_empty(self):
        self.assertEqual(decode({"structuredContent": {}, "content": [{"type": "text", "text": "bad"}]}), {})
