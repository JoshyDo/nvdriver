import contextlib
import io
from pathlib import Path
import runpy
import subprocess
import unittest
from unittest.mock import patch


MAIN = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools/draft_nudge.py"))["main"]


class DraftNudgeCliTimeoutTest(unittest.TestCase):
    def test_timeout_remains_visible_with_partial_stderr(self):
        for stderr, detail in ((b"", ""), ("Antwort: €\n".encode(), ": Antwort: €"),
                               (b"Antwort: \xe2\x82", ": Antwort: �")):
            with self.subTest(stderr=stderr):
                failure = subprocess.TimeoutExpired(["fake"], 120, stderr=stderr)

                def run(*args, **kwargs):
                    raise failure

                with (patch.dict(MAIN.__globals__, run=run),
                      contextlib.redirect_stderr(io.StringIO()) as errors):
                    self.assertEqual(MAIN([]), 1)
                self.assertEqual(
                    errors.getvalue(),
                    f"failed: GitHub API command timed out after 120 seconds{detail}\n",
                )
