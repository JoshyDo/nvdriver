import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, patch


check = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools/post_release_check.py"))["check"]


class ReleaseTagIdentityTests(unittest.TestCase):
    def test_prerelease_field_must_be_boolean(self):
        for tag, numeric_flag in (("v0.3.2", 0), ("v0.3.2-rc1", 1)):
            for fields in ({}, {"isPrerelease": numeric_flag}, {"isPrerelease": None}):
                with self.subTest(tag=tag, fields=fields):
                    run = Mock(return_value=json.dumps({"tagName": tag, "assets": [], **fields}))
                    with (patch.dict(check.__globals__, run=run),
                          self.assertRaisesRegex(ValueError, "isPrerelease must be a JSON boolean") as raised):
                        check(tag)
                    self.assertIn(tag, str(raised.exception))
                    run.assert_called_once()

    def test_prerelease_flag_must_match_each_tag_kind(self):
        for tag, expected in (("v0.3.2", False), ("v0.3.2-rc1", True)):
            for flag, diagnostic in ((expected, "missing, duplicate or unexpected release assets"),
                                     (not expected, "release prerelease flag mismatch")):
                with self.subTest(tag=tag, flag=flag):
                    run = Mock(return_value=json.dumps({"tagName": tag, "isPrerelease": flag, "assets": []}))
                    with (patch.dict(check.__globals__, run=run),
                          self.assertRaisesRegex(ValueError, diagnostic)):
                        check(tag)
                    run.assert_called_once()

    def test_wrong_tag_names_both_versions_before_downloading(self):
        run = Mock(return_value=json.dumps({
            "tagName": "v0.4.0", "isPrerelease": False, "assets": [],
        }))
        with (patch.dict(check.__globals__, run=run),
              self.assertRaisesRegex(ValueError, r"requested 'v0\.3\.2', received 'v0\.4\.0'")):
            check("v0.3.2")
        run.assert_called_once()
        self.assertEqual(run.call_args.args[:4], ("gh", "release", "view", "v0.3.2"))
