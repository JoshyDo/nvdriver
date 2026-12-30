"""Check validation's fallback worker report without starting workers."""
from pathlib import Path
import os
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools/validate_all.sh"


class ValidateWorkerReportTests(unittest.TestCase):
    def test_worker_without_report_links_only_log_opened_in_this_run(self):
        fallback, = (line.strip() for line in SCRIPT.read_text().splitlines()
                     if 'echo "FAIL ${NAME[i]} (ended with status $status' in line)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = root / "run"
            run.mkdir()
            log = root / "modules.log"
            log.write_text("synthetic output\n")
            # The report is created at launch (2000); a log older than it is from a previous run (1000).
            for existing, log_mtime, expected in (
                ("", 1000, "FAIL modules (ended with status 143)\n"),
                ("", 3000, f"FAIL modules (ended with status 143, see {log})\n"),
                ("FAIL modules (current worker report)\n", 3000, "FAIL modules (current worker report)\n"),
            ):
                with self.subTest(existing=existing, log_mtime=log_mtime):
                    report = run / "0"
                    report.write_text(existing)
                    os.utime(report, (2000, 2000))
                    os.utime(log, (log_mtime, log_mtime))
                    subprocess.run(
                        ["/bin/bash", "-c",
                         'i=0; NAME=(modules); status=143; LOGS=$1; RUN_DIR=$2\n' + fallback,
                         "fallback", str(root), str(run)],
                        check=True, timeout=5,
                    )
                    self.assertEqual(report.read_text(), expected)


if __name__ == "__main__":
    unittest.main()
