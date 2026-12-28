import contextlib
import hashlib
import io
import json
from pathlib import Path
import re
import runpy
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[2] / "tools/gpu_firmware_trace_map.py"
main = runpy.run_path(str(SCRIPT))["main"]


class TraceMapPathTests(unittest.TestCase):
    def test_equal_basenames_keep_their_own_export_paths(self):
        symbols = re.findall(r"^    add\('(\d+)'", SCRIPT.read_text(), re.MULTILINE)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            export = root / "export"
            entries = []
            expected = {}
            for index, suffix in enumerate(symbols, start=1):
                name = f"_nv{suffix}rm"
                path = export / f"part-{index}" / "synthetic.c"
                body = f"synthetic body {index}\n".encode()
                path.parent.mkdir(parents=True)
                path.write_bytes(body)
                entries.append({
                    "name": name, "decompiler_output": str(path.relative_to(export)),
                    "mapped_entry": f"{index:x}", "ELF_st_value": index, "ELF_size": len(body),
                })
                expected[name] = (str(path), hashlib.sha256(body).hexdigest())
            (export / "original-symbol-export-map.jsonl").write_text(
                "\n".join(map(json.dumps, reversed(entries))) + "\n"
            )
            (root / "reports").mkdir()
            with mock.patch.dict(main.__globals__, ROOT=root), contextlib.redirect_stdout(io.StringIO()):
                main(["--export-dir", str(export)])
            report = json.loads((root / "reports/gpu-firmware-live-trace-map.json").read_text())
        self.assertGreater(len(expected), 1)
        self.assertEqual({
            row["symbol"]: (row["decompiler_file"], row["decompiler_sha256"])
            for row in report["symbols"]
        }, expected)
