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


    def test_reverse_completion_keeps_status_and_diagnosis_with_step(self):
        source = SCRIPT.read_text()
        collect = source.split("        i= dep=", 1)[1].split(
            "\n    done\n    ((shown == n))", 1)[0]
        publish, = (line.strip() for line in source.splitlines()
                    if line.lstrip().startswith("while ((shown < n))"))
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / "groups").mkdir()
            (run / "1.status").write_text("7\n")
            (run / "1").write_text("FAIL audit (current audit diagnosis)\n")
            script = """
RUN_DIR=$1
NAME=(modules audit)
STEP_PID=(101 102)
PID_STEP[101]=0 PID_STEP[102]=1
CPUS=(1 1) GIB=(1 1) began=(0 0)
shown=0 n=2 rc=0 cpus_free=0 gib_free=0
: "${EPOCHREALTIME:=1.000000}"
t0=0
exec 3>"$RUN_DIR/times"
jobs() { if [ "$first_running" = yes ]; then echo 101; fi; }
wait() { [ "$1" = 101 ] || exit 99; return 143; }
stop_steps() { [ "$1" = 101 ] || exit 99; }
collect() {
    while :; do
        i= dep=""" + collect + """
        break
    done
}
publish() { """ + publish + """; }
first_running=yes
collect
[ "${STATUS[1]}" = 7 ] && [ -z "${STATUS[0]:-}" ] || exit 98
publish
printf 'buffered at %s\\n' "$shown"
first_running=no
collect
publish
printf 'statuses: %s %s; result: %s\\n' "${STATUS[0]}" "${STATUS[1]}" "$rc"
"""
            result = subprocess.run(
                ["/bin/bash", "-c", script, "reverse-completion", str(run)],
                capture_output=True, text=True, check=True, timeout=5,
            )
            self.assertEqual(result.stdout.splitlines(), [
                "buffered at 0",
                "FAIL modules (ended with status 143)",
                "FAIL audit (current audit diagnosis)",
                "statuses: 143 7; result: 1",
            ])


if __name__ == "__main__":
    unittest.main()
