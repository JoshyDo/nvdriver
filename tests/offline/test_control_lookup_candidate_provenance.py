import contextlib
import hashlib
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from git_isolation import isolate_git_env


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "bench_control_lookup.py"


class CandidateProvenanceTests(unittest.TestCase):
    def setUp(self):
        isolate_git_env(self)

    def test_new_lookup_is_measurable_but_unreadable_head_is_an_error(self):
        main = runpy.run_path(str(SCRIPT))["main"]
        bench = main.__globals__
        check_output = subprocess.check_output

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                return check_output(["git", *args], cwd=root, text=True).strip()

            git("init", "-q")
            for name in ("SERVER", "TABLE"):
                path = root / bench[name]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(name.encode())
            git("add", ".")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "Fixture without lookup")
            head = git("rev-parse", "HEAD")
            (root / bench["LOOKUP"]).write_bytes(b"new local lookup")
            cases = "first early_7 early_15 early_31 middle last miss mixed".split()
            rows = "".join(f"{case},{pair},10,12,42\n" for case in cases for pair in range(9))

            def fake_output(command, **kwargs):
                if command[0] == "git":
                    if command[:3] == ["git", "show", f"{head}:{bench['TABLE']}"]:
                        table_reads.append(command)
                        if fail_read and len(table_reads) == 2:
                            raise subprocess.CalledProcessError(128, command)
                    return check_output(command, **kwargs)
                return "synthetic" if command[0] == "rustc" else rows

            for fail_read in (False, True):
                table_reads = []
                out = io.StringIO()
                with (
                    patch.object(sys, "argv", [str(SCRIPT), head, "--no-affinity"]),
                    patch("subprocess.check_output", side_effect=fake_output),
                    patch.dict(bench, ROOT=root, linear_baseline=lambda _: True,
                               run_in_process_group=lambda *a, **k: None, cpu_model=lambda: "synthetic"),
                    contextlib.redirect_stdout(out),
                ):
                    if fail_read:
                        with self.assertRaises(subprocess.CalledProcessError):
                            main()
                    else:
                        main()
                if fail_read:
                    self.assertEqual(out.getvalue(), "")
                else:
                    report = json.loads(out.getvalue())
                    self.assertFalse(report["candidate_matches_head"])
                    self.assertEqual(report["candidate_sha256"], hashlib.sha256(b"new local lookup").hexdigest())

    def test_candidate_metadata_describes_the_copied_sources(self):
        main = runpy.run_path(str(SCRIPT))["main"]
        bench = main.__globals__
        check_output = subprocess.check_output

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                return check_output(["git", *args], cwd=root, text=True).strip()

            git("init", "-q")
            for name in ("SERVER", "TABLE", "LOOKUP"):
                path = root / bench[name]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(name.encode())
            git("add", ".")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "Fixture")
            head = git("rev-parse", "HEAD")
            lookup = root / bench["LOOKUP"]

            def fake_output(command, **kwargs):
                if command[0] == "git":
                    return check_output(command, **kwargs)
                if command[0] == "rustc":
                    return "synthetic"
                cases = "first early_7 early_15 early_31 middle last miss mixed".split()
                return "".join(f"{case},{pair},10,12,42\n" for case in cases for pair in range(9))

            for source in (b"LOOKUP", b"local edit"):
                with self.subTest(source=source):
                    lookup.write_bytes(source)
                    harness = bench["HARNESS"] + f"\n// test variant: {source!r}\n"

                    def fake_build(command, **kwargs):
                        self.assertEqual((Path(command[-1]).parent / "control_lookup.rs").read_bytes(), source)
                        self.assertEqual(Path(command[-3]).read_bytes(), harness.encode())
                        lookup.write_bytes(b"later edit")

                    out = io.StringIO()
                    with (
                        patch.object(sys, "argv", [str(SCRIPT), head, "--no-affinity"]),
                        patch("subprocess.check_output", side_effect=fake_output),
                        patch.dict(bench, ROOT=root, HARNESS=harness, linear_baseline=lambda _: True,
                                   run_in_process_group=fake_build, cpu_model=lambda: "synthetic"),
                        contextlib.redirect_stdout(out),
                    ):
                        main()
                    report = json.loads(out.getvalue())
                    self.assertEqual(report["candidate_head"], head)
                    self.assertEqual(report["candidate_matches_head"], source == b"LOOKUP")
                    self.assertEqual(report["candidate_sha256"], hashlib.sha256(source).hexdigest())
                    self.assertEqual(report["harness_sha256"], hashlib.sha256(harness.encode()).hexdigest())


if __name__ == "__main__":
    unittest.main()
