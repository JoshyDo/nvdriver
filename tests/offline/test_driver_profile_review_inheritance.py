import ast
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class DriverProfileReviewInheritanceTests(unittest.TestCase):
    def test_inherited_item_requires_review_in_the_release_that_raised_it(self):
        source = Path(__file__).resolve().parents[2] / "tools/driver_profile.py"
        origin, base, release = "615.71.09", "620.85.02", "621.73.03"
        item = {"id": "fixture:change", "evidence": "fixture-digest", "blocking": True}
        review = json.dumps({item["id"]: {"evidence": item["evidence"]}})

        with patch("subprocess.Popen", side_effect=AssertionError("external process forbidden")):
            nodes = [
                node for node in ast.parse(source.read_text()).body
                if isinstance(node, ast.FunctionDef) and node.name in {"open_items", "review_closes"}
            ]
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for version in (origin, base, release):
                    (root / version).mkdir()
                (root / f"{base}.json").write_text(json.dumps({"base": origin}))
                (root / f"{release}.json").write_text(json.dumps({"base": base}))
                (root / base / "reviewed.json").write_text(review)
                (root / release / "reviewed.json").write_text(review)
                namespace = {
                    "DATA": root, "REPORTS": root, "json": json,
                    "previous": lambda _: None, "first_items": lambda _: [item],
                    "report_items": lambda *_: [],
                }
                exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), namespace)
                self.assertEqual(namespace["open_items"](release), [item])
                (root / origin / "reviewed.json").write_text(review)
                self.assertEqual(namespace["open_items"](release), [])
