# SPDX-License-Identifier: MIT
"""Exercise only the scanout gate's result parser against fake helper output."""

from pathlib import Path
import subprocess
import tempfile
import unittest


class ScanoutGateResultTests(unittest.TestCase):
    def test_requires_result_with_all_requested_flips(self):
        source = (Path(__file__).resolve().parents[2] / "scanout-retest.sh").read_text(
            encoding="utf-8"
        )
        _, start, after_start = source.partition("\nSTAGE1=error\n")
        self.assertTrue(start, "parser start marker missing from scanout-retest.sh")
        body, end, _ = after_start.partition("\n# Filter only against")
        self.assertTrue(end, "parser end marker missing from scanout-retest.sh")
        parser = "STAGE1=error\n" + body
        with tempfile.TemporaryDirectory() as work:
            for frames, result, expected in (
                ("003", "MODE 800x600@60\n", "fail"),
                ("003", "RESULT pass class=physical\n", "fail"),
                ("003", "RESULT pass flips=2/3 class=physical\n", "fail"),
                ("003", "RESULT pass flips=2/2 class=physical\n", "fail"),
                ("003", "RESULT pass flips=3/3 class=physical\n", "pass"),
                ("1", "RESULT pass flips=1/10 class=physical\n", "fail"),
                ("10", "RESULT pass flips=1/1 class=physical\n", "fail"),
                ("1", "RESULT pass flips=1/1 fps=60.0 connector=DP-1 800x600@60 class=physical\n", "pass"),
                ("10", "RESULT pass flips=10/10 class=physical\n", "pass"),
                ("1000000", "RESULT pass flips=1000000/1000000 class=physical\n", "pass"),
                ("1", "RESULT pass flips=1/1 class=physical\nRESULT pass flips=0/1 class=physical\n", "fail"),
                ("1", "RESULT fail flip-timeout\nRESULT pass flips=1/1 class=physical\n", "fail"),
            ):
                with self.subTest(frames=frames, result=result):
                    (Path(work) / "stage1.log").write_text(result)
                    run = subprocess.run(
                        ["bash", "-uc", 'WORK=$1 FRAMES=$2 STAGE_RC=0 CONNECTOR=\n'
                         + parser + '\nprintf "%s\\n" "$STAGE1"', "test", work, frames],
                        check=True, capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(run.stdout.strip(), expected)


if __name__ == "__main__":
    unittest.main()
