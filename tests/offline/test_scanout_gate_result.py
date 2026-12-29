# SPDX-License-Identifier: MIT
"""Exercise only the scanout gate's result parser against fake helper output."""

from pathlib import Path
import subprocess
import tempfile
import unittest


class ScanoutGateResultTests(unittest.TestCase):
    def test_requires_result_with_all_requested_flips(self):
        source = (Path(__file__).resolve().parents[2] / "scanout-retest.sh").read_text()
        parser = "STAGE1=error\n" + source.split("\nSTAGE1=error\n", 1)[1].split(
            "\n# Filter only against", 1
        )[0]
        with tempfile.TemporaryDirectory() as work:
            for result, expected in (
                ("MODE 800x600@60\n", "fail"),
                ("RESULT pass class=physical\n", "fail"),
                ("RESULT pass flips=2/3 class=physical\n", "fail"),
                ("RESULT pass flips=2/2 class=physical\n", "fail"),
                ("RESULT pass flips=3/3 class=physical\n", "pass"),
            ):
                with self.subTest(result=result):
                    (Path(work) / "stage1.log").write_text(result)
                    run = subprocess.run(
                        ["bash", "-uc", 'WORK=$1 FRAMES=003 STAGE_RC=0 CONNECTOR=\n'
                         + parser + '\nprintf "%s\\n" "$STAGE1"', "test", work],
                        check=True, capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(run.stdout.strip(), expected)


if __name__ == "__main__":
    unittest.main()
