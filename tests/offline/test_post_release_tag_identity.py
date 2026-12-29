import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, patch


check = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools/post_release_check.py"))["check"]


class ReleaseTagIdentityTests(unittest.TestCase):
    def test_wrong_tag_names_both_versions_before_downloading(self):
        run = Mock(return_value=json.dumps({
            "tagName": "v0.4.0", "isPrerelease": False, "assets": [],
        }))
        with (patch.dict(check.__globals__, run=run),
              self.assertRaisesRegex(ValueError, r"requested 'v0\.3\.2', received 'v0\.4\.0'")):
            check("v0.3.2")
        run.assert_called_once()
        self.assertEqual(run.call_args.args[:4], ("gh", "release", "view", "v0.3.2"))
