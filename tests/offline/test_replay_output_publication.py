import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch


GENERATOR = Path(__file__).resolve().parents[2] / "tools/generate_software_control_replay.py"
MAIN = runpy.run_path(str(GENERATOR))["main"]


class ReplayOutputPublicationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(MAIN.__globals__, R=self.root))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.replay = self.root / "reports/software-controls-replay-original.json"
        self.fixture = self.root / "src/nvidia/tests/fixtures/software_controls.rs"
        self.source = self.replay.with_name("software-controls-replay-original-rea.json")
        self.source.parent.mkdir()
        self.write_capture("02")
        MAIN([])
        self.previous = (self.replay.read_bytes(), self.fixture.read_bytes())
        self.current = self.write_capture("03")

    def write_capture(self, response):
        capture = {"records": [dict(label="fixture", request="0x1", input_top="aa",
                                    input_payload="", response=response, payload="")]}
        self.source.write_text(json.dumps({
            "evidence_id": "synthetic",
            "normalized_result": {"frames": [{"data": json.dumps(capture)}]},
        }))
        return capture

    def assert_no_staging(self):
        for path in (self.replay, self.fixture):
            self.assertEqual(list(path.parent.glob(f".{path.name}-*")), [])

    def test_second_staging_write_does_not_replace_outputs(self):
        write = Path.write_text
        failure = OSError("fixture staging failed")

        def partial_write(path, text, **kwargs):
            if path == self.fixture or (path.name == "new" and path.parent.parent == self.fixture.parent):
                write(path, text[:1], **kwargs)
                raise failure
            return write(path, text, **kwargs)

        with patch.object(Path, "write_text", partial_write), self.assertRaises(OSError) as raised:
            MAIN([])
        self.assertIs(raised.exception, failure)
        self.assertEqual((self.replay.read_bytes(), self.fixture.read_bytes()), self.previous)
        self.assert_no_staging()

    def test_second_replacement_restores_replay(self):
        replace = os.replace
        failure = OSError("fixture replacement failed")

        def fail_fixture(source, destination):
            if destination == self.fixture:
                self.assertEqual(json.loads(self.replay.read_bytes()), self.current)
                raise failure
            replace(source, destination)

        with patch("os.replace", side_effect=fail_fixture), self.assertRaises(OSError) as raised:
            MAIN([])
        self.assertIs(raised.exception, failure)
        self.assertEqual((self.replay.read_bytes(), self.fixture.read_bytes()), self.previous)
        self.assert_no_staging()

    def test_success_and_check_without_replacing_files(self):
        MAIN([])
        self.assertEqual(json.loads(self.replay.read_bytes()), self.current)
        self.assertIn(b"&[0x03]", self.fixture.read_bytes())
        self.assert_no_staging()

        with patch("os.replace", side_effect=AssertionError("unexpected replacement")):
            MAIN(["--check"])
            self.fixture.write_bytes(self.previous[1])
            with self.assertRaisesRegex(SystemExit, "stale .*software_controls.rs"):
                MAIN(["--check"])
        self.assertEqual(json.loads(self.replay.read_bytes()), self.current)
        self.assertEqual(self.fixture.read_bytes(), self.previous[1])
