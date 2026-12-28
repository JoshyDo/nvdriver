import contextlib
import io
import json
from pathlib import Path
import runpy
import struct
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[2] / "tools/extract_rmapi_memory_workload.py"
main = runpy.run_path(str(SCRIPT))["main"]


def row(escape, *values):
    payload = struct.pack(f"<{len(values)}I", *values).hex()
    return dict(device="synthetic-ctl", request=hex(escape), before=payload,
                after=payload, params_before="", params_after="")


class DeviceAssociationTests(unittest.TestCase):
    def test_missing_selected_subdevice_does_not_publish_statistics(self):
        rows = [row(0x2b, 1, 1, 2, 0x80), row(0x2b, 9, 2, 3, 0x2080)]
        with tempfile.TemporaryDirectory() as tmp:
            capture, target = self.paths(tmp, rows)
            output = io.StringIO()
            with mock.patch.dict(main.__globals__, TARGET=target), contextlib.redirect_stdout(output):
                with self.assertRaisesRegex(SystemExit, "no RM subdevice allocation .* for device 0x2"):
                    main(["--input", str(capture)])
            self.assertFalse(target.exists())
            self.assertEqual(output.getvalue(), "")

    def test_repeated_bootstrap_rows_do_not_inflate_operation_counts(self):
        bootstrap = [row(0x2b, 1, 1, 2, 0x80), row(0x2b, 1, 2, 3, 0x2080)]
        rows = bootstrap * 2 + [row(0x2b, 1, 3, 4, 0x40)]
        with tempfile.TemporaryDirectory() as tmp:
            capture, target = self.paths(tmp, rows)
            output = io.StringIO()
            with mock.patch.dict(main.__globals__, TARGET=target), contextlib.redirect_stdout(output):
                main(["--input", str(capture)])
            operations = json.loads(target.read_text())["operations"]
        self.assertEqual(json.loads(output.getvalue()), {"alloc": 1})
        self.assertEqual([(op["index"], op["kind"]) for op in operations], [(4, "alloc")])

    @staticmethod
    def paths(tmp, rows):
        root = Path(tmp)
        capture = root / "synthetic.jsonl"
        capture.write_text("".join(json.dumps(item) + "\n" for item in rows))
        return capture, root / "workload.json"
