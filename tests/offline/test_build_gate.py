"""Check the aggregate Build gate without running the workflow."""
from pathlib import Path
import re
import subprocess
import unittest

import yaml


class BuildGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workflow = Path(__file__).resolve().parents[2] / ".github/workflows/build.yml"
        cls.jobs = yaml.safe_load(workflow.read_text())["jobs"]
        cls.gate = cls.jobs["build-gate"]

    def test_gate_needs_every_other_job(self):
        self.assertCountEqual(self.gate["needs"], self.jobs.keys() - {"build-gate"})
        condition = self.gate["if"].removeprefix("${{").removesuffix("}}").strip()
        self.assertIn(condition, (
            "always()",
            "always() && (github.event_name != 'pull_request' || !github.event.pull_request.draft)",
        ))

    def test_gate_rejects_unsuccessful_job_results(self):
        step, = self.gate["steps"]
        variables = step["env"]
        aggregate = "NEEDS_RESULTS" in variables
        if aggregate:
            self.assertEqual(variables["NEEDS_RESULTS"], "${{ join(needs.*.result, ' ') }}")
        else:
            bindings = {}
            for variable, expression in variables.items():
                match = re.fullmatch(r"\$\{\{ needs\.([\w-]+)\.result \}\}", expression)
                if match:
                    bindings[variable] = match[1]
            self.assertCountEqual(bindings.values(), self.gate["needs"])
            self.assertEqual(variables["DOCS_ONLY"], "${{ needs.changes.outputs.docs_only }}")

        successes = dict.fromkeys(self.gate["needs"], "success")
        cases = [(successes, False, 0), (dict.fromkeys(successes, ""), False, 1)]
        failures = ("failure", "cancelled", "skipped")
        if not aggregate:
            failures += ("",)
        for job in successes:
            for result in failures:
                cases.append(({**successes, job: result}, False, 1))
        if not aggregate:
            docs = dict.fromkeys(successes, "skipped")
            docs["changes"] = "success"
            cases.extend([(docs, True, 0), (docs, False, 1)])
            for job in docs:
                for result in ("failure", "cancelled", ""):
                    cases.append(({**docs, job: result}, True, 1))
            cases.append(({**docs, "changes": "skipped"}, True, 1))

        for results, docs_only, expected in cases:
            with self.subTest(results=results, docs_only=docs_only):
                if aggregate:
                    env = {"NEEDS_RESULTS": " ".join(results.values()).strip()}
                else:
                    env = {variable: results[job] for variable, job in bindings.items()}
                    env["DOCS_ONLY"] = str(docs_only).lower()
                verdict = subprocess.run(
                    ["/bin/bash", "-c", step["run"]],
                    env=env,
                    capture_output=True, text=True, timeout=5, check=False,
                )
                self.assertEqual(verdict.returncode, expected, verdict.stdout + verdict.stderr)
