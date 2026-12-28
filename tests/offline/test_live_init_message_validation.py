import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch


class LiveInitMessageValidationTests(unittest.TestCase):
    def test_invalid_second_message_does_not_replace_report(self):
        source = Path(__file__).resolve().parents[2] / "tools/summarize_original_live_init.py"
        summarize = runpy.run_path(str(source))["main"]
        bundle = {"records": [{"operation": "frida_session_status", "normalized_result": {
            "messages_truncated": False,
            "messages": [
                {"payload": {"kind": "cuda_enter", "name": "cuInit", "tid": 1}},
                None,
                {"payload": {"kind": "cuda_leave", "name": "cuInit", "tid": 1, "result": 0}},
            ],
        }}]}
        with (
            patch.object(Path, "is_file", return_value=True),
            patch.object(Path, "read_text", return_value=json.dumps(bundle)),
            patch.object(Path, "write_text") as write,
            self.assertRaisesRegex(SystemExit, "invalid message 2 .*rea-evidence-bundle.json"),
        ):
            summarize(["synthetic"])
        write.assert_not_called()
