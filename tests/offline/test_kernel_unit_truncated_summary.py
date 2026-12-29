from pathlib import Path
import subprocess
import tempfile
import unittest


class KernelUnitTruncatedSummaryTests(unittest.TestCase):
    def test_only_complete_worker_summaries_count(self):
        script = Path(__file__).resolve().parents[2] / "tools/test_kernel_unit.sh"
        report = script.read_text().split('cat "$out"/log.*\n', 1)[1]
        complete = "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out"
        with tempfile.TemporaryDirectory() as out:
            Path(out, "log.0").write_text(complete + "\n")
            for suffix, expected in (("; finished in 0.01s\n", 0), ("", 1)):
                with self.subTest(suffix=suffix):
                    second = complete if suffix else complete.split("0 measured", 1)[0].rstrip()
                    Path(out, "log.1").write_text(second + suffix)
                    result = subprocess.run(
                        ["/bin/sh", "-ec", 'out=$1 total=2 status=0 shards=2\n' + report,
                         "summary", out],
                        capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(result.returncode, expected, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
