import contextlib
from hashlib import sha256
import io
import json
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "bench_hardware_index.py"


class HardwareIndexScriptSnapshotTests(unittest.TestCase):
    def test_report_hash_does_not_follow_script_replacement_during_measurement(self):
        main = runpy.run_path(str(SCRIPT))["main"]
        original = b"original benchmark script"
        script_bytes = original

        def fake_read(path):
            return script_bytes if path == SCRIPT else b"candidate fixture"

        def fake_output(command, **kwargs):
            nonlocal script_bytes
            if command[:2] == ["git", "show"]:
                return b"baseline fixture"
            if command[0] in ("git", "rustc"):
                return "synthetic"
            script_bytes = b"replacement benchmark script"
            return "1\n" * 11

        stdout = io.StringIO()
        with (
            patch.object(sys, "argv", [str(SCRIPT), "baseline", "--pairs", "1"]),
            patch.object(Path, "read_bytes", fake_read),
            patch("subprocess.check_output", side_effect=fake_output),
            patch("platform.platform", return_value="synthetic host"),
            patch("os.sched_getaffinity", return_value={1}, create=True),
            patch("os.sched_setaffinity", create=True),
            patch.dict(main.__globals__, run_in_process_group=lambda *args, **kwargs: None),
            contextlib.redirect_stdout(stdout),
        ):
            main()

        self.assertNotEqual(script_bytes, original)
        self.assertEqual(json.loads(stdout.getvalue())["script_sha256"], sha256(original).hexdigest())


if __name__ == "__main__":
    unittest.main()
