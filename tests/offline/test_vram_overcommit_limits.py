import contextlib
import io
from pathlib import Path
import runpy
import sys
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[2] / "tools/vram_overcommit.py"
main = runpy.run_path(str(SCRIPT))["main"]


class VramLimitTests(unittest.TestCase):
    def test_limit_is_forwarded_in_whole_mib_across_default_chunk_boundary(self):
        for total, override, expected in ((106, None, 63), (107, None, 64), (107, 65, 65)):
            argv = ["runner", "--beside", "synthetic", "--only", "beside"]
            if override is not None:
                argv.extend(["--hold", str(override)])
            together = mock.Mock(return_value={"programs": []})
            with self.subTest(total=total, override=override), mock.patch.object(sys, "argv", argv), \
                    mock.patch.dict(main.__globals__, {
                        "environment": lambda: {"memory.total": str(total), "uuid": "synthetic"},
                        "run_process_group": mock.Mock(),
                        "together": together,
                    }), contextlib.redirect_stdout(io.StringIO()):
                self.assertFalse(main())
            self.assertEqual(together.call_args.args[1:], (["cuda"], expected, "synthetic"))
