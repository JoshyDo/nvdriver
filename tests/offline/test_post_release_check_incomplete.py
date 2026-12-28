"""Verify incomplete releases with a local substitute for all gh commands."""

import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import post_release_check


class IncompleteReleaseTests(unittest.TestCase):
    def test_missing_download_and_empty_archive_fail_before_attestation(self):
        tag = "v1.2.3"
        archive = "nvdriver-dkms-1.2.3.tar.gz"
        payloads = {archive: b"", "core.cdx.json": b'{"bomFormat":"CycloneDX"}'}
        payloads["SHA256SUMS"] = "".join(
            f"{hashlib.sha256(data).hexdigest()}  {name}\n"
            for name, data in payloads.items()
        ).encode()

        for omit_archive in (True, False):
            with self.subTest(omit_archive=omit_archive):
                def fake_gh(*args):
                    if args[1:3] == ("release", "view"):
                        return json.dumps({
                            "tagName": tag, "isPrerelease": False,
                            "assets": [{"name": name} for name in payloads],
                        })
                    self.assertEqual(args[1:3], ("release", "download"))
                    name = args[args.index("--pattern") + 1]
                    directory = Path(args[args.index("--dir") + 1])
                    if name != archive or not omit_archive:
                        (directory / name).write_bytes(payloads[name])

                with patch.object(post_release_check, "run", side_effect=fake_gh):
                    if omit_archive:
                        with self.assertRaises(FileNotFoundError):
                            post_release_check.check(tag)
                    else:
                        with self.assertRaisesRegex(ValueError, "empty release artifact"):
                            post_release_check.check(tag)
