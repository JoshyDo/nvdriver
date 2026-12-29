import contextlib
import io
from pathlib import Path
import runpy
import subprocess
import unittest
from unittest.mock import patch


MAIN = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools/pr_labels.py"))["main"]


class PrLabelTimeoutTest(unittest.TestCase):
    def test_timeout_remains_visible_with_partial_stderr(self):
        for stderr, detail in ((b"", ""), ("Antwort: €\n".encode(), ": Antwort: €"),
                               (b"Antwort: \xe2\x82", ": Antwort: �")):
            with self.subTest(stderr=stderr):
                failure = subprocess.TimeoutExpired(["fake", "request details"], 3, stderr=stderr)

                def fake_gh(args):
                    if args[1] == "-X":
                        raise failure

                with (patch.dict(MAIN.__globals__,
                                 _gh=fake_gh,
                                 repo_labels=lambda _: {"size/XS", "area/docs"},
                                 fetch_labels=lambda *_: {"size/S", "area/docs"},
                                 fetch_files=lambda *_: [
                                     dict(filename="docs/guide.md", additions=2, deletions=0),
                                 ]),
                      contextlib.redirect_stderr(io.StringIO()) as errors,
                      contextlib.redirect_stdout(io.StringIO())):
                    self.assertEqual(MAIN(["--pr", "7", "--apply"]), 1)
                self.assertEqual(errors.getvalue(), f"#7 failed: GitHub API command timed out after 3 seconds{detail}\n")
