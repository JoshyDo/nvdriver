import contextlib
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock

from tools import extract_rmapi_memory_workload as extractor


def event(escape, *values):
    payload = struct.pack(f"<{len(values)}I", *values).hex()
    return {"device": "/dev/nvidiactl", "request": hex(escape),
            "before": payload, "after": payload, "params_before": "", "params_after": ""}


class IncompleteWorkloadTest(unittest.TestCase):
    def test_truncated_events_cannot_produce_a_workload(self):
        complete = [event(0x2B, 1, 0, 2, 0x80), event(0x2B, 1, 2, 3, 0x2080)]
        for tail, message in (
            (event(0x2B, 2, 0, 4), "truncated RM allocation reply at event 2"),
            (event(0x4E, 1, 2), "truncated RM reply at event 2"),
        ):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                capture, target = root / "synthetic.jsonl", root / "output.json"
                capture.write_text("\n".join(map(json.dumps, [*complete, tail])))
                with mock.patch.object(extractor, "TARGET", target), contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(SystemExit, message):
                        extractor.main(["--input", str(capture)])
                self.assertFalse(target.exists())
