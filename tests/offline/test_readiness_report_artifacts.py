import contextlib
import hashlib
import io
import json
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[2] / "tools/verify_generation_readiness.py"
MEASURED = (
    "generated contracts=7, reused subsystem selectors=6, simulated lifecycle "
    "callbacks=4, unchanged historical route selections=1024"
)


class ReadinessReportTests(unittest.TestCase):
    def test_conflicting_measurements_are_rejected_in_both_orders(self):
        conflicting = MEASURED.replace("callbacks=4", "callbacks=3")
        for lines in ((MEASURED, conflicting), (conflicting, MEASURED)):
            with self.subTest(lines=lines):
                output, verify, _ = self.fixture("\n".join(lines))
                with self.assertRaisesRegex(RuntimeError, "missing measured Rust fixture counters"):
                    verify()
                self.assertEqual(output.getvalue(), "")
                self.doCleanups()

    def test_report_hashes_the_generated_contract_input(self):
        output, verify, rendered = self.fixture(MEASURED)
        verify()
        report = json.loads(output.getvalue())
        artifact = report["files"]["src/contracts.rs"]
        self.assertEqual(artifact["sha256"], hashlib.sha256(rendered.encode()).hexdigest())
        self.assertEqual(artifact["bytes"], len(rendered.encode()))
        self.assertEqual(artifact["lines"], 2)

    def fixture(self, stdout):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        generation = mock.Mock()
        generation.observe.return_value = {"class_observation": {"evidence": {}}, "components": []}
        generation.check.return_value = {"decisions": {"unknown": 11}}
        rendered = "// synthetic contracts\n// Unicode: λ\n"
        generation.render.return_value = rendered
        generation.run_cargo.return_value = SimpleNamespace(stdout=stdout)
        with mock.patch.dict(sys.modules, generation_integration=generation):
            verify = runpy.run_path(str(SCRIPT))["verify"]
        stack.enter_context(mock.patch.dict(verify.__globals__, ROOT=root))
        stack.enter_context(mock.patch.dict("os.environ", CARGO_TARGET_DIR=str(root / "target")))
        stack.enter_context(mock.patch("subprocess.check_output", return_value="synthetic\n"))
        output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        return output, lambda: verify(SimpleNamespace(json=True)), rendered
