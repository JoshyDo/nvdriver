import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch


class PublishedProfileTests(unittest.TestCase):
    def test_incomplete_profile_and_swapped_generation_files(self):
        source = Path(__file__).resolve().parents[2] / "tools/driver_profile.py"
        complete = runpy.run_path(str(source))["published_generation_complete"]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(complete.__globals__, DATA=Path(tmp)):
            version = "620.73.04"
            root = Path(tmp) / version
            root.mkdir()
            facts = root / "facts.json"
            for text in ("null", "[]", '{"generation":null}'):
                with self.subTest(text=text):
                    facts.write_text(text)
                    self.assertFalse(complete(version))

            tables = root / "rmapi-tables-open.json"
            sources = root / "sources.json"
            tables.write_bytes(b'{"tables":[]}')
            sources.write_bytes(b'{"sources":[]}')
            facts.write_text(json.dumps({"generation": {
                f"data/{path.name}": hashlib.sha256(path.read_bytes()).hexdigest()
                for path in (tables, sources)
            }}))
            self.assertTrue(complete(version))
            with patch.dict(complete.__globals__, sha256=lambda _: self.unreadable()):
                self.assertFalse(complete(version))
            tables.write_bytes(sources.read_bytes())
            self.assertFalse(complete(version))
            sources.unlink()
            self.assertFalse(complete(version))

    @staticmethod
    def unreadable():
        raise OSError("synthetic read failure")
