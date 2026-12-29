import contextlib
import io
import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, patch


run = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools/fingerprint.py"))["run"]


class FingerprintMatchOrderTests(unittest.TestCase):
    def test_open_match_wins_in_either_order(self):
        body = f"<!-- {run.__globals__['MARKER']}: synthetic -->"
        closed = {"number": 10, "state": "closed", "body": body}
        opened = {"number": 11, "state": "open", "body": body}
        for issues in ([closed, opened], [opened, closed], [closed]):
            with self.subTest(issues=issues), contextlib.redirect_stdout(io.StringIO()):
                responses = [json.dumps({"jobs": [], "url": "fixture", "headSha": "abc"}), ""]
                expected = ([["issue", "reopen", "10"], ["issue", "comment", "10"]]
                            if len(issues) == 1 else [["issue", "comment", "11"]])
                gh = Mock(side_effect=responses + [""] * 2)
                with patch.dict(run.__globals__, all_labeled_issues=lambda _: issues,
                                fingerprint=lambda *_: "synthetic", _gh=gh):
                    self.assertEqual(run("fixture/repo", 1, False), 0)
                self.assertEqual([call.args[0][:3] for call in gh.call_args_list[2:]], expected)
