import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch


class TraceFixtureTests(unittest.TestCase):
    def test_input_precedence_and_formatter_failure_preserve_outputs(self):
        script = Path(__file__).resolve().parents[2] / "tools/generate_trace_fixtures.py"
        main = runpy.run_path(str(script))["main"]
        namespace = main.__globals__
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            default = root / namespace["CAPTURE_REL"]
            default.parent.mkdir(parents=True)
            explicit = root / "explicit.jsonl"
            find_input = namespace["find_input"]
            with patch.dict(os.environ, NV_RS_ANALYSIS_ROOT=tmp, RUSTFMT="mock-rustfmt"), \
                    patch.dict(namespace, ROOT=root):
                with self.assertRaisesRegex(SystemExit, "input capture not found"):
                    find_input()
                default.write_text("invalid fallback\n")
                self.assertEqual(find_input(), default)
                with self.assertRaisesRegex(SystemExit, "input capture not found"):
                    find_input(explicit)
                payload = {"params_before": "", "params_after": ""}
                rows = [
                    dict(payload, request="0x462b", before=before, after="00" * 48)
                    for before in ["00" * 16 + "01" + "00" * 31] * 203 + ["00" * 48] * 18
                ] + [dict(payload, request="0x462a", before="00" * 8 + "59818020", after="00")] * 8
                explicit.write_text("".join(json.dumps(row) + "\n" for row in rows))
                fixture = root / "src/nvidia/tests/recorded_trace.rs"
                fixture.parent.mkdir(parents=True)
                report = root / "reports/trace-fixture-provenance.json"
                for output in (fixture, report):
                    output.write_bytes(b"previous output")
                failure = subprocess.CalledProcessError(1, ["mock-rustfmt"])
                with patch.object(subprocess, "check_output", side_effect=failure) as formatter:
                    with self.assertRaises(subprocess.CalledProcessError) as caught:
                        main(["--input", str(explicit)])
                    self.assertIs(caught.exception, failure)
                    formatter.assert_called_once()
                for output in (fixture, report):
                    self.assertEqual(output.read_bytes(), b"previous output")
