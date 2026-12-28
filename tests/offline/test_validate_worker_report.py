"""Check validation's fallback worker report without starting workers."""
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/validate_all.sh"


class ValidateWorkerReportTests(unittest.TestCase):
    def test_worker_without_report_does_not_link_stale_step_log(self):
        fallback, = (line.strip() for line in SCRIPT.read_text().splitlines()
                     if 'echo "FAIL ${NAME[i]} (ended with status $status' in line)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = root / "run"
            run.mkdir()
            stale_log = root / "modules.log"
            stale_log.write_text("synthetic previous-run output\n")
            for existing in ("", "FAIL modules (current worker report)\n"):
                with self.subTest(existing=existing):
                    report = run / "0"
                    report.write_text(existing)
                    subprocess.run(
                        ["/bin/bash", "-c",
                         'i=0; NAME=(modules); status=143; LOGS=$1; RUN_DIR=$2\n' + fallback,
                         "fallback", str(root), str(run)],
                        check=True, timeout=5,
                    )
                    self.assertEqual(report.read_text(), existing or
                                     "FAIL modules (ended with status 143)\n")


if __name__ == "__main__":
    unittest.main()
